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
    "Continue the assigned work within the existing budget."
)


def assign_search(
    db: sqlite3.Connection, task: str, actor: str, lease: int, directions: list[str]
) -> str | None:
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
    queries: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        max_length=3
    )
    sources: list[HttpUrl] = Field(max_length=3)
    finding: Annotated[str, Field(min_length=1, max_length=600)]
    test: Annotated[str, Field(min_length=1, max_length=320)]

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.outcome != "blocked" and not self.queries:
            raise ValueError("Include at least one search query")
        if self.outcome == "found" and not self.sources:
            raise ValueError("Include a primary source URL")
        return self

    def message(self, task: str, direction: str) -> str:
        return "\n".join(
            [
                f"Literature · {task} · {direction[:120]} · {self.outcome}",
                *self.queries,
                *map(str, self.sources),
                self.finding,
                self.test,
            ]
        )
