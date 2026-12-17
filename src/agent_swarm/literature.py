import sqlite3
from typing import Annotated, Literal, Self

from pydantic import Field, HttpUrl, model_validator

from .config import Strict

INSTRUCTIONS = (
    "Use native web search if available and permitted. Use only public concepts. "
    "Never send private data, prompts, candidates or run identifiers. "
    "Read primary sources, follow references and check newer work that cites them. Compare constraints and metrics. "
    "Call report_literature this turn with representative queries, primary links, gaps and a falsifiable test. "
    "Distinguish adaptations from published results. Report blocked access or no match honestly. "
    "For a review, read the exact note revision. Challenge its strongest claim, compare hypotheses, metrics and constraints, and give comparison when found. No match never establishes priority. "
    "Continue the assigned work within the existing budget."
)


def assign_search(
    db: sqlite3.Connection, task: str, actor: str, lease: int, directions: list[str]
) -> str | None:
    if review := take_review(db, task, actor, lease):
        return review
    used = {
        r[0]
        for r in db.execute("SELECT direction FROM literature WHERE task=?", (task,))
    }
    for direction in directions:
        if direction not in used:
            db.execute(
                "INSERT INTO literature(task,direction,actor,lease) VALUES(?,?,?,?)",
                (task, direction, actor, lease),
            )
            return direction
    return None


class LiteratureReport(Strict):
    outcome: Literal["found", "no_match", "blocked"]
    comparison: (
        Literal["established", "related", "contradicts", "inconclusive"] | None
    ) = None
    queries: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        max_length=3
    )
    sources: list[HttpUrl] = Field(max_length=3)
    finding: Annotated[str, Field(min_length=1, max_length=600)]
    test: Annotated[str, Field(min_length=1, max_length=320)]

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.comparison is not None and self.outcome != "found":
            raise ValueError("Comparison requires published evidence")
        if self.outcome != "blocked" and not self.queries:
            raise ValueError("Include at least one search query")
        if self.outcome == "found" and not self.sources:
            raise ValueError("Include a primary source URL")
        return self

    def message(self, task: str, direction: str) -> str:
        return "\n".join(
            [
                f"Literature · {task} · {direction[:120]} · {self.comparison or self.outcome}",
                *self.queries,
                *map(str, self.sources),
                self.finding,
                self.test,
            ]
        )


class Assignment(Strict):
    note_id: int = Field(gt=0, le=2**63 - 1)
    revision: int = Field(gt=0, le=2**63 - 1)
    question: str = Field(min_length=1, max_length=400)
    mode: Literal["search", "challenge"] = "challenge"
    task: str | None = None


def schedule(db: sqlite3.Connection, request: Assignment, task: str) -> int:
    if not db.execute(
        "SELECT 1 FROM note_revisions WHERE note_id=? AND revision=? AND current=1",
        (request.note_id, request.revision),
    ).fetchone():
        raise ValueError("Read the current note revision before requesting review")
    params = (task, request.note_id, request.revision, request.mode, request.question)
    row = db.execute(
        """SELECT id FROM reviews WHERE task=? AND note_id=? AND revision=? AND mode=?
        AND question=? COLLATE NOCASE AND report IS NULL""",
        params,
    ).fetchone()
    if row:
        return int(row[0])
    number = db.execute(
        "INSERT INTO reviews(task,note_id,revision,mode,question) VALUES(?,?,?,?,?)",
        params,
    ).lastrowid
    assert number is not None
    return number


def take_review(
    db: sqlite3.Connection, task: str, actor: str, lease: int
) -> str | None:
    if actor == "supervisor":
        return None
    row = db.execute(
        """SELECT id,note_id,revision,mode,question FROM reviews r
        WHERE task=? AND report IS NULL
        AND NOT EXISTS (SELECT 1 FROM agents WHERE agents.lease=r.lease)
        AND EXISTS (SELECT 1 FROM note_revisions n WHERE n.note_id=r.note_id AND n.revision=r.revision AND n.current=1)
        AND NOT EXISTS (SELECT 1 FROM note_revisions n WHERE n.note_id=r.note_id AND n.author=?)
        ORDER BY id LIMIT 1""",
        (task, actor),
    ).fetchone()
    if not row:
        return None
    number, note, revision, mode, question = row
    direction = f"Review {number} turn {lease} · {mode} · notes_read note_id={note} revision={revision}. {question}"
    db.execute("UPDATE reviews SET lease=? WHERE id=?", (lease, number))
    db.execute(
        "INSERT INTO literature(task,direction,actor,lease) VALUES(?,?,?,?)",
        (task, direction, actor, lease),
    )
    return direction
