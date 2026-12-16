from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .problem import Score, checked_score

type Number = int | float
type Label = Annotated[str, Field(min_length=1, max_length=80)]


class Metadata(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        str_strip_whitespace=True,
        allow_inf_nan=False,
    )


class Constraint(Metadata):
    name: Label
    op: Literal["<=", ">=", "=", "<", ">"]
    limit: Number
    unit: str = Field(default="", max_length=24)


class Objective(Metadata):
    field: Label
    direction: Literal["min", "max"]
    label: Label | None = None
    unit: str = Field(default="", max_length=24)

    def read(self, score: Score) -> Number:
        value = score.get(self.field) if isinstance(score, dict) else None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError(f"Expected a measured number for {self.field}")
        checked_score(value)
        return value


class Point(Metadata):
    key: str
    values: tuple[Number, ...]
    dominated_by: tuple[str, ...]


class Frontier(Metadata):
    objectives: tuple[Objective, ...]
    points: tuple[Point, ...]


class Regimes(Metadata):
    constraints: dict[str, tuple[Constraint, ...]] = Field(default_factory=dict)
    objectives: tuple[Objective, ...] = ()
    share_champions: bool = False

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        fields = [o.field for o in self.objectives]
        if len(fields) == 1 or len(fields) != len(set(fields)):
            raise ValueError("A frontier needs at least two distinct measured fields")
        return self

    def values(self, score: Score) -> tuple[Number, ...]:
        return tuple(o.read(score) for o in self.objectives)

    def frontier(self, scores: dict[str, Score]) -> Frontier | None:
        if not self.objectives:
            return None
        values = {k: self.values(score) for k, score in scores.items()}
        oriented = {
            k: tuple(
                v if o.direction == "max" else -v
                for o, v in zip(self.objectives, row, strict=True)
            )
            for k, row in values.items()
        }

        def dominates(a: str, b: str) -> bool:
            return oriented[a] != oriented[b] and all(
                x >= y for x, y in zip(oriented[a], oriented[b], strict=True)
            )

        return Frontier(
            objectives=self.objectives,
            points=tuple(
                Point(
                    key=k,
                    values=row,
                    dominated_by=tuple(
                        other for other in values if dominates(other, k)
                    ),
                )
                for k, row in values.items()
            ),
        )
