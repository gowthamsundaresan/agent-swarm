import json
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from .problem import Problem, Score, checked_score, encode
from .regimes import Constraint, Frontier

if TYPE_CHECKING:
    from .store import Store


class Presentation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=2000)
    metric: str = Field(default="Score", min_length=1, max_length=80)
    unit: str = Field(default="", max_length=20)
    precision: int = Field(default=2, ge=0, le=8)
    higher_is_better: bool = True
    value: Callable[[Score], int | float] | None = None

    def number(self, score: Score) -> int | float | None:
        value = self.value(score) if self.value else score
        if isinstance(value, dict) and not self.value:
            return None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("Invalid display metric")
        encode(value)
        return value

    def label(self, score: Score) -> str:
        value = self.number(score)
        if value is None:
            return encode(score)[:160]
        return f"{value:,.{self.precision}f}{self.unit}"

    def lift(self, before: Score, after: Score) -> str:
        a, b = self.number(before), self.number(after)
        if a is None or b is None:
            return "Improved"
        gain = b - a if self.higher_is_better else a - b
        suffix = " pp" if self.unit == "%" else self.unit
        return f"{gain:+,.{self.precision}f}{suffix}"


class Standing(BaseModel, frozen=True):
    key: str
    title: str
    description: str
    metric: str
    baseline: str
    current: str
    baseline_value: int | float | None
    current_value: int | float | None
    lift: str | None
    team: str | None
    constraints: tuple[Constraint, ...] = ()


class Merge(BaseModel, frozen=True):
    revision: str
    at: float
    task: str
    team: str
    before: str
    after: str
    lift: str
    change: str = Field(min_length=1, max_length=300)


class Report(BaseModel, frozen=True):
    version: str
    revision: str
    tasks: tuple[Standing, ...]
    merges: tuple[Merge, ...]
    frontier: Frontier | None = None


def build_report(store: "Store", history: list[dict[str, Any]]) -> Report:
    problems: dict[str, Problem] = (
        store.suite.problems if store.suite else {store.config.problem: store.problem}
    )
    displays = {
        k: child.presentation()
        or Presentation(title=k, description=child.describe()[:2000])
        for k, child in problems.items()
    }

    def split(row: dict[str, Any]) -> tuple[dict[str, Score], dict[str, Any]]:
        scores, candidates = row["score"], json.loads(row["candidate"])
        if store.suite:
            return scores, candidates
        return {store.config.problem: scores}, {store.config.problem: candidates}

    initial, candidates = split(history[0])
    scores = initial
    winners: dict[str, str] = {}
    merges: list[Merge] = []
    for row in history[1:]:
        updated, next_candidates = split(row)
        (key,) = [name for name in problems if scores[name] != updated[name]]
        before, after = checked_score(scores[key]), checked_score(updated[key])
        display = displays[key]
        team = row["actor"].split("/")[0]
        winners[key] = team
        summary = problems[key].describe_change(candidates[key], next_candidates[key])
        merges.append(
            Merge(
                revision=row["revision"],
                at=row["at"],
                task=key,
                team=team,
                before=display.label(before),
                after=display.label(after),
                lift=display.lift(before, after),
                change=" ".join(summary.split())[:300],
            )
        )
        scores, candidates = updated, next_candidates

    regimes = store.suite.regimes if store.suite else None
    tasks = tuple(
        Standing(
            key=k,
            title=d.title,
            description=d.description,
            metric=d.metric,
            baseline=d.label(initial[k]),
            current=d.label(scores[k]),
            baseline_value=d.number(initial[k]),
            current_value=d.number(scores[k]),
            lift=d.lift(initial[k], scores[k]) if k in winners else None,
            team=winners.get(k),
            constraints=regimes.constraints.get(k, ()) if regimes else (),
        )
        for k, d in displays.items()
    )
    return Report(
        version=store.problem.version,
        revision=history[-1]["revision"],
        tasks=tasks,
        merges=tuple(merges),
        frontier=regimes.frontier({k: scores[k] for k in problems})
        if regimes
        else None,
    )


def refresh(store: "Store") -> None:
    from .store import event, rows

    if time.monotonic() < store.retry_report_at:
        return
    try:
        with store.transaction(False) as db:
            tip = db.execute(
                "SELECT revision FROM domain.winners WHERE revision IS NOT NULL ORDER BY ordinal DESC LIMIT 1"
            ).fetchone()
            if not tip or (
                store.report
                and tip[0] == store.report.revision
                and not store.retry_report_at
            ):
                return
            history = rows(
                db,
                "SELECT revision,at,actor,score,candidate FROM domain.winners WHERE revision IS NOT NULL ORDER BY ordinal",
            )
        report = build_report(store, history)
        store.report = report
        store.problem.write_run_report(report, store.path.resolve().parent / "report")
        store.retry_report_at = 0
    except Exception as exc:
        if not store.retry_report_at:
            message = (
                f"Report refresh failed ({type(exc).__name__}). Retrying in 30 seconds."
            )
            logging.warning(message)
            with store.transaction() as db:
                event(db, "system", "error", message)
        store.retry_report_at = time.monotonic() + 30
