"""Public contract for trusted, operator-installed optimization problems."""

import asyncio
import inspect
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Any, Protocol, cast

from pydantic import BaseModel, JsonValue

from .config import Post, Submit
from .scheduling import Scheduling as Scheduling

if TYPE_CHECKING:
    from .reporting import Presentation, Report

type Score = int | float | dict[str, JsonValue]


def encode(value: object, limit: int = 512 * 1024) -> str:
    """Canonical JSON, including the spacing used by pre-existing vector trials."""
    data = json.dumps(value, sort_keys=True, allow_nan=False)
    if len(data) > limit:
        raise ValueError("JSON exceeds the size limit")
    return data


def checked_score(value: object) -> Score:
    if type(value) not in (int, float, dict) or value == {}:
        raise ValueError("Expected a numeric score or a nonempty metrics object")
    if type(value) is int and not -(2**63) <= value < 2**63:
        raise ValueError("Integer score outside SQLite range")
    result = json.loads(encode(value, 4096))
    if result != value:
        raise ValueError("Metrics must round-trip through JSON")
    return cast(Score, result)


@dataclass(frozen=True)
class Baseline:
    """A trusted starting solution with its already verified result."""

    candidate: JsonValue
    score: Score


@dataclass(frozen=True)
class ProblemTool:
    name: str
    description: str
    arguments: type[BaseModel]
    run: Callable[..., object]
    allow_supervisor: bool = False


class Problem(ABC):
    """Implement in a separate package. Keep validation, comparison and display methods fast and deterministic."""

    version: str

    @abstractmethod
    def describe(self) -> str: ...

    @abstractmethod
    def baseline(self) -> Baseline: ...

    @abstractmethod
    def validate(self, candidate: JsonValue) -> None:
        """Raise ValueError for invalid submissions."""

    @abstractmethod
    def evaluate(self, candidate: JsonValue) -> Score | Awaitable[Score]: ...

    @abstractmethod
    def compare(self, challenger: Score, incumbent: Score) -> bool:
        """Return True only for a strict improvement."""

    def search_space_size(self) -> int | None:
        return None

    def presentation(self) -> "Presentation | None":
        return None

    def describe_change(self, previous: JsonValue, candidate: JsonValue) -> str:
        if isinstance(previous, dict) and isinstance(candidate, dict):
            keys = sorted(
                k
                for k in previous.keys() | candidate.keys()
                if k not in candidate
                or k not in previous
                or previous[k] != candidate[k]
            )
            if keys:
                return "Changed " + ", ".join(keys[:8])
        if isinstance(previous, list) and isinstance(candidate, list):
            count = abs(len(previous) - len(candidate)) + sum(
                a != b for a, b in zip(previous, candidate, strict=False)
            )
            return f"Changed {count} entries"
        return "Updated candidate"

    def write_report(self, report: "Report") -> None:
        """Optionally export a verified report after publication, outside the DB lock."""
        return None

    def tools(self) -> Iterable[ProblemTool]:
        return ()

    def solved(self, score: Score) -> bool:
        return False


def validate_candidate(problem: Problem, data: str) -> None:
    if problem.validate(json.loads(data)) is not None:
        raise ValueError("Validation must raise on failure and return None on success")


def improves(problem: Problem, challenger: Score, incumbent: Score) -> bool:
    """Reject ties and contradictory orderings before publishing anything."""
    forward = problem.compare(challenger, incumbent)
    if type(forward) is not bool:
        raise ValueError("Comparison must return a boolean")
    if forward and (
        challenger == incumbent or problem.compare(incumbent, challenger) is not False
    ):
        raise ValueError("Comparison must define strict improvement")
    return forward


def checked_baseline(problem: Problem) -> tuple[str, Score]:
    initial = problem.baseline()
    data = encode(initial.candidate)
    validate_candidate(problem, data)
    result = checked_score(initial.score)
    improves(problem, result, result)
    return data, result


class VectorProblem(Protocol):
    version: str
    instruction: str
    baseline: list[int]

    def score(self, candidate: list[int]) -> int: ...


class Legacy(Problem):
    def __init__(self, source: VectorProblem):
        self.source = source
        self.version = source.version

    def demo_action(
        self, turn: int, actor: str, score: int, best: list[int]
    ) -> Post | Submit:
        if not isinstance(self.source, Scheduling):
            raise ValueError("This problem has no scripted demo")
        return self.source.demo_action(turn, actor, score, best)

    def describe(self) -> str:
        return self.source.instruction

    def baseline(self) -> Baseline:
        value = cast(JsonValue, self.source.baseline)
        return Baseline(value, self.evaluate(value))

    def validate(self, candidate: JsonValue) -> None:
        if (
            not isinstance(candidate, list)
            or not 1 <= len(candidate) <= 4096
            or any(type(i) is not int for i in candidate)
        ):
            raise ValueError("Expected a nonempty integer vector")

    def evaluate(self, candidate: JsonValue) -> int:
        self.validate(candidate)
        score = self.source.score(cast(list[int], candidate))
        if type(score) is not int:
            raise ValueError("Legacy evaluators must return integer points")
        return score

    def compare(self, challenger: Score, incumbent: Score) -> bool:
        return cast(int, challenger) > cast(int, incumbent)

    def solved(self, score: Score) -> bool:
        bound = getattr(self.source, "upper_bound", None)
        return bound is not None and cast(int, score) >= bound


def adapt(problem: Problem | VectorProblem) -> Problem:
    if isinstance(problem, Problem):
        return problem
    return Legacy(problem)


def registered_tools(problem: Problem) -> dict[str, ProblemTool]:
    tools: dict[str, ProblemTool] = {}
    for tool in problem.tools():
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", tool.name)
            or tool.name in tools
            or not tool.description.strip()
            or tool.arguments.model_config.get("extra") != "forbid"
            or not callable(tool.run)
        ):
            raise ValueError("Invalid or duplicate problem tool")
        tools[tool.name] = tool
    if len(tools) > 32:
        raise ValueError("At most 32 problem tools")
    return tools


async def invoke(fn: Callable[..., object], *args: object) -> Any:
    """Keep synchronous extension code off the controller event loop."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    result = await asyncio.to_thread(fn, *args)
    return await result if inspect.isawaitable(result) else result


def resolve(name: str) -> Problem:
    """Only operator-installed packages can register trusted evaluators."""
    if name == "scheduling":
        return Legacy(Scheduling())
    plugins = list(entry_points(group="agent_swarm.problems", name=name))
    if len(plugins) != 1:
        raise ValueError(f"Expected one installed evaluator for {name}")
    problem = adapt(plugins[0].load()())
    if not problem.version.strip() or not problem.describe().strip():
        raise ValueError("Problem version and instructions are required")
    return problem
