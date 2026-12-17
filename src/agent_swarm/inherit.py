import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .problem import checked_score, improves, invoke, validate_candidate
from .store import Row, Store, event, pack_score, rows


async def replay(store: Store, source: Path) -> int:
    path = (source / "state.sqlite").resolve(strict=True)
    if path.samefile(store.path) or store.suite or store.config.standings != "run":
        raise ValueError("Use a separate single-problem run with private standings")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as old:
        old.row_factory = sqlite3.Row
        old.execute("BEGIN")
        if not old.execute(
            "SELECT 1 FROM run WHERE paused=1 AND NOT EXISTS (SELECT 1 FROM agents WHERE lease IS NOT NULL)"
        ).fetchone():
            raise ValueError("Pause and drain the source first")
        trials = rows(
            old, "SELECT id,actor,hypothesis,candidate,score FROM trials ORDER BY id"
        )
    if not trials:
        raise ValueError("No experiments to inherit")
    for trial in trials:
        validate_candidate(store.problem, trial["candidate"])
        score = checked_score(
            await invoke(store.problem.evaluate, json.loads(trial["candidate"]))
        )
        if score != trial["score"]:
            raise ValueError(f"Score changed for prior trial {trial['id']}")
        trial["score"] = score
    with store.transaction() as db:
        if not db.execute(
            "SELECT 1 FROM run WHERE paused=1 AND NOT EXISTS (SELECT 1 FROM agents WHERE lease IS NOT NULL) AND NOT EXISTS (SELECT 1 FROM prior_trials)"
        ).fetchone():
            raise ValueError("Destination must be paused, idle and unseeded")
        previous, _ = store.best(db)
        best = previous
        winner: Row | None = None
        for trial in trials:
            db.execute(
                "INSERT INTO prior_trials VALUES(?,?,?,?,?,?)",
                (
                    trial["id"],
                    source.name,
                    trial["actor"],
                    trial["hypothesis"],
                    trial["candidate"],
                    pack_score(trial["score"]),
                ),
            )
            if improves(store.problem, trial["score"], best):
                best = trial["score"]
                winner = trial
        if winner:
            inserted = db.execute(
                "INSERT INTO trials VALUES(NULL,?,?,?,?,?,?,1,NULL)",
                (
                    time.time(),
                    "operator",
                    f"Replayed {source.name} trial {winner['id']}",
                    winner["candidate"],
                    pack_score(best),
                    pack_score(previous),
                ),
            )
            store.enqueue(db, inserted.lastrowid)
        event(
            db,
            "operator",
            "message",
            f"Replayed {len(trials)} archived experiments from {source.name}. Use get_experiment with prior=true and the original trial number. Historical hypotheses are unverified.",
            "global",
        )
    return len(trials)
