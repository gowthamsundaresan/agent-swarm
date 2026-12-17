import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from .config import Strict
from .store import Row, Store

Number = Annotated[int, Field(gt=0, le=2**63 - 1)]
HEADER = "note_id,revision,title,summary,author,updated"


class Search(Strict):
    query: str = Field(default="", max_length=160)
    offset: int = Field(default=0, ge=0)


class Read(Strict):
    note_id: Number
    revision: Number | None = None


class Write(Strict):
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=280)
    markdown: Annotated[
        str, StringConstraints(strip_whitespace=False, min_length=1, max_length=16000)
    ]
    note_id: Number | None = None
    expected_revision: Number | None = None
    messages: list[Number] = Field(default_factory=list[int], max_length=12)
    trials: list[Number] = Field(default_factory=list[int], max_length=12)
    kind: Literal["observation", "numerical", "conjecture", "mathematics"] = (
        "observation"
    )
    certificate: Number | None = None
    reviewed: list[Number] = Field(default_factory=list[int], max_length=3)

    @model_validator(mode="after")
    def check_note(self) -> Self:
        if (self.kind == "mathematics") != (self.certificate is not None):
            raise ValueError("Mathematical notes need a published certificate")
        if not self.markdown.strip():
            raise ValueError("A note needs a body")
        if (self.note_id is None) != (self.expected_revision is None):
            raise ValueError("Revisions require a note ID and expected revision")
        if len(self.title.splitlines()) != 1 or len(self.summary.splitlines()) > 3:
            raise ValueError("Use a single title and at most three summary lines")
        return self


def key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def search(db: sqlite3.Connection, request: Search) -> Row:
    words = key(request.query).split()
    results: list[Row] = []
    skip = request.offset
    for row in db.execute(
        f"SELECT {HEADER} FROM note_revisions WHERE current=1 ORDER BY updated DESC,note_id DESC"
    ):
        text = key(row["title"] + " " + row["summary"])
        if not all(word in text for word in words):
            continue
        if skip:
            skip -= 1
        elif len(results) == 10:
            return dict(notes=results, next_offset=request.offset + 10)
        else:
            results.append(dict(row))
    return dict(notes=results, next_offset=None)


def read(db: sqlite3.Connection, request: Read) -> Row:
    row = db.execute(
        f"SELECT {HEADER},markdown,refs FROM note_revisions WHERE note_id=? "
        "AND ((? IS NULL AND current=1) OR revision=?)",
        (request.note_id, request.revision, request.revision),
    ).fetchone()
    if not row:
        return {"error": "No such note or revision"}
    result = dict(row)
    refs = json.loads(result.pop("refs"))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='reviews'").fetchone():
        refs["reviews"] = reviews(db, request.note_id, row["revision"])
    return result | refs


def related(db: sqlite3.Connection, title: str) -> list[Row]:
    words = set(re.findall(r"\w+", title))
    matches: list[tuple[int, Row]] = []
    for row in db.execute(
        f"SELECT {HEADER},title_key FROM note_revisions WHERE current=1 ORDER BY note_id"
    ):
        other = set(re.findall(r"\w+", row["title_key"]))
        overlap = len(words & other)
        if overlap and 2 * overlap >= len(words | other):
            matches.append(
                (overlap, {k: row[k] for k in row.keys() if k != "title_key"})
            )
    matches.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in matches[:3]]


def write(
    db: sqlite3.Connection, actor: str, action: Write, evidence: Row | None = None
) -> Row:
    title_key = key(action.title)
    digest = hashlib.sha256(action.markdown.replace("\r\n", "\n").encode()).hexdigest()
    note_id = action.note_id
    if note_id is not None:
        latest = db.execute(
            "SELECT revision FROM note_revisions WHERE note_id=? AND current=1",
            (note_id,),
        ).fetchone()
        if not latest or latest[0] != action.expected_revision:
            return dict(
                error="Read the latest revision before editing", note_id=note_id
            )
    duplicate = db.execute(
        f"SELECT {HEADER} FROM note_revisions WHERE current=1 AND note_id!=? AND (title_key=? OR digest=?) LIMIT 1",
        (note_id or 0, title_key, digest),
    ).fetchone()
    if duplicate:
        return dict(error="Existing title or body", existing=dict(duplicate))
    if note_id is None:
        matches = related(db, title_key)
        if any(m["note_id"] not in action.reviewed for m in matches):
            return dict(
                error="Revise a related note or retry with reviewed IDs if distinct",
                related=matches,
            )
    for seq in action.messages:
        if not db.execute(
            "SELECT 1 FROM events WHERE seq=? AND kind='message' AND target='global'",
            (seq,),
        ).fetchone():
            return dict(error="Only global board messages can be cited")
    for trial in action.trials:
        if not db.execute("SELECT 1 FROM trials WHERE id=?", (trial,)).fetchone():
            return dict(error="Unknown trial")
    if action.certificate is not None and (
        not evidence or evidence.get("id") != action.certificate
    ):
        raise ValueError("Unknown certificate")
    refs = json.dumps(
        dict(
            messages=action.messages,
            trials=action.trials,
            kind=action.kind,
            evidence=evidence,
        )
    )
    if note_id is None:
        note_id = db.execute(
            "SELECT coalesce(max(note_id),0)+1 FROM note_revisions"
        ).fetchone()[0]
    else:
        if db.execute(
            "SELECT 1 FROM note_revisions WHERE note_id=? AND current=1 AND title=? AND summary=? AND digest=? AND refs=?",
            (note_id, action.title, action.summary, digest, refs),
        ).fetchone():
            return dict(
                note_id=note_id, revision=action.expected_revision, unchanged=True
            )
        db.execute(
            "UPDATE note_revisions SET current=0 WHERE note_id=? AND current=1",
            (note_id,),
        )
    revision = (action.expected_revision or 0) + 1
    db.execute(
        "INSERT INTO note_revisions(note_id,revision,current,title,title_key,summary,markdown,digest,refs,author,updated) "
        "VALUES(?,?,1,?,?,?,?,?,?,?,?)",
        (
            note_id,
            revision,
            action.title,
            title_key,
            action.summary,
            action.markdown,
            digest,
            refs,
            actor,
            time.time(),
        ),
    )
    return dict(note_id=note_id, revision=revision)


def run(store: Store, actor: str, lease: int, request: Search | Read | Write) -> Row:
    with store.transaction(isinstance(request, Write)) as db:
        store.check_lease(db, actor, lease)
        if isinstance(request, Search):
            return search(db, request)
        if isinstance(request, Read):
            return read(db, request)
        evidence = None
        if request.certificate is not None:
            if store.suite:
                raise ValueError("A certificate requires a single problem")
            evidence = store.problem.certificate(request.certificate)
        return write(db, actor, request, evidence)


def export(state: Path, output: Path) -> int:
    uri = (state / "state.sqlite").resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        ids = db.execute(
            "SELECT note_id FROM note_revisions WHERE current=1 ORDER BY note_id"
        )
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
        count = 0
        for (number,) in ids:
            note = read(db, Read(note_id=number))
            lines = [
                f"# {note['title']}",
                "",
                note["summary"],
                "",
                f"Note {number} · Revision {note['revision']} · {note['author']}",
            ]
            for name in ("messages", "trials"):
                if note[name]:
                    lines.append(name.title() + " · " + ", ".join(map(str, note[name])))
            for item in ("kind", "evidence", "reviews"):
                if note.get(item):
                    lines.append(json.dumps({item: note[item]}, ensure_ascii=False))
            with (output / f"note-{number}.md").open("x", encoding="utf-8") as file:
                file.write("\n".join([*lines, "", note["markdown"], ""]))
            count += 1
        return count
    finally:
        db.close()


def reviews(db: sqlite3.Connection, note_id: int, revision: int) -> list[Row]:
    results: list[Row] = []
    for row in db.execute(
        """SELECT r.id,r.task,r.mode,r.question,r.report,l.actor,l.seq,
        CASE WHEN r.report IS NOT NULL THEN l.outcome
        WHEN a.lease IS NOT NULL THEN 'assigned' ELSE 'pending' END AS status
        FROM reviews r LEFT JOIN literature l ON l.lease=r.lease
        LEFT JOIN agents a ON a.lease=r.lease WHERE note_id=? AND revision=?
        ORDER BY r.id DESC""",
        (note_id, revision),
    ):
        item = dict(row)
        if item["report"]:
            item["report"] = json.loads(item["report"])
        results.append(item)
    return results


def research_view(db: sqlite3.Connection) -> Row:
    findings: list[Row] = []
    for row in db.execute(
        f"SELECT {HEADER},refs FROM note_revisions WHERE current=1 ORDER BY updated DESC LIMIT 50"
    ):
        item = dict(row)
        item.update(json.loads(item.pop("refs")))
        item["reviews"] = reviews(db, item["note_id"], item["revision"])[:5]
        findings.append(item)
    searches = [
        dict(r)
        for r in db.execute("""SELECT l.direction,l.actor,l.seq,l.outcome,e.text FROM literature l
        LEFT JOIN events e ON e.seq=l.seq LEFT JOIN agents a ON a.lease=l.lease
        WHERE l.seq IS NOT NULL OR a.lease IS NOT NULL ORDER BY l.lease DESC LIMIT 20""")
    ]
    return dict(
        notes=findings,
        searches=searches,
        prior=db.execute("SELECT count(*) FROM prior_trials").fetchone()[0],
    )
