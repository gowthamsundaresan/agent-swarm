"""Publish the durable promotion queue to a private, local solution ref."""

import json
import os
import subprocess

from .reporting import refresh
from .store import Store, rows


def publish(store: Store) -> None:
    _publish(store)
    refresh(store)


def _publish(store: Store) -> None:
    repo = store.domain / "solutions.git"
    ref = "refs/heads/main"
    alias = f"refs/heads/solutions/{store.config.problem}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Agent Swarm",
        GIT_COMMITTER_NAME="Agent Swarm",
        GIT_AUTHOR_EMAIL="swarm@localhost",
        GIT_COMMITTER_EMAIL="swarm@localhost",
    )

    def git(*args: str, data: str = "") -> str:
        return subprocess.run(
            ["git", "--git-dir", str(repo), *args],
            input=data,
            text=True,
            env=env,
            capture_output=True,
            check=True,
        ).stdout.strip()

    with store.transaction() as db:
        pending = rows(
            db, "SELECT * FROM domain.winners WHERE revision IS NULL ORDER BY ordinal"
        )

        def reconcile() -> None:
            db.execute(
                """UPDATE trials SET revision=(SELECT revision FROM domain.winners
                 WHERE source=? AND trial=trials.id) WHERE promoted=1 AND revision IS NULL""",
                (store.run_id,),
            )

        if not pending:
            if db.execute(
                "SELECT 1 FROM trials WHERE promoted=1 AND revision IS NULL"
            ).fetchone():
                reconcile()
            return
        if not (repo / "HEAD").exists():
            git("init", "--bare", "--quiet")
            git("symbolic-ref", "HEAD", ref)
            git("symbolic-ref", alias, ref)
        parent = db.execute(
            "SELECT revision FROM domain.winners WHERE revision IS NOT NULL ORDER BY ordinal DESC LIMIT 1"
        ).fetchone()
        prev = parent[0] if parent else ""
        expected = prev
        for trial in pending:
            blob = git(
                "hash-object",
                "-w",
                "--stdin",
                data=json.dumps(
                    dict(
                        version=store.problem.version,
                        trial=trial["trial"],
                        score=trial["score"],
                        candidate=json.loads(trial["candidate"]),
                        actor=trial["actor"],
                    ),
                    indent=2,
                )
                + "\n",
            )
            tree = git("mktree", data=f"100644 blob {blob}\tsolution.json\n")
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = (
                f"@{int(trial['at'])} +0000"
            )
            rev = git(
                "commit-tree",
                tree,
                *(["-p", prev] if prev else []),
                data=f"Trial {trial['trial']} • {trial['score']} points\n"
                if type(trial["score"]) is int
                else f"Trial {trial['trial']} • verified improvement\n",
            )
            db.execute(
                "UPDATE domain.winners SET revision=? WHERE ordinal=?",
                (rev, trial["ordinal"]),
            )
            if trial["source"] == store.run_id:
                db.execute(
                    "UPDATE trials SET revision=? WHERE id=?", (rev, trial["trial"])
                )
            prev = rev
        # A crash after update-ref but before COMMIT replays the same batch.
        if git("for-each-ref", "--format=%(objectname)", ref) != prev:
            git("update-ref", ref, prev, expected or "0" * len(prev))
        reconcile()
