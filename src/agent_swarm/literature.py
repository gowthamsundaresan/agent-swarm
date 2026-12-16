import sqlite3
from typing import Annotated, Literal, Self

from pydantic import Field, HttpUrl, model_validator

from .config import Strict

SEARCHES = {
    "applications": "Which adjacent fields use the same physical or mathematical mechanism? Search at least two applications using their terminology, including recent work.",
    "designs": "Who has built or optimized a comparable system? Search for primary designs, inverse methods and reproducible baselines using domain synonyms.",
    "limits": "What bounds or impossibility results apply? Search for equivalent extremal problems in other disciplines and check their assumptions.",
}

INSTRUCTIONS = (
    "Use native web search if available and permitted. Use only public concepts. "
    "Never send private data, prompts, candidates or run identifiers. "
    "Name the mechanism and target effect in the terms researchers use. Search for papers with those terms, beyond generic optimizers. "
    "Read primary sources, follow references and check newer work that cites them. Compare constraints and metrics. "
    "Call report_literature this turn with representative queries, primary links, gaps and a falsifiable test. "
    "Distinguish adaptations from published results. Report blocked access or no match honestly. "
    "Continue the assigned work within the existing budget."
)


def assign_search(
    db: sqlite3.Connection, task: str, actor: str, lease: int
) -> str | None:
    used = {
        r[0] for r in db.execute("SELECT angle FROM literature WHERE task=?", (task,))
    }
    for angle in SEARCHES:
        if angle not in used:
            db.execute(
                "INSERT INTO literature(task,angle,actor,lease) VALUES(?,?,?,?)",
                (task, angle, actor, lease),
            )
            return angle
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

    def message(self, task: str, angle: str) -> str:
        return "\n".join(
            [
                f"Literature · {task} · {angle} · {self.outcome}",
                *self.queries,
                *map(str, self.sources),
                self.finding,
                self.test,
            ]
        )
