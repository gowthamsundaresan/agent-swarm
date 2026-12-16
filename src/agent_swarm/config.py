from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

Name = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,39}$")]
Text = Annotated[str, Field(min_length=1, max_length=2000)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class Model(Strict):
    harness: Literal["codex", "claude"]
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,80}$")]
    auth: Literal["subscription", "api"] = "subscription"
    profile: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")] | None = None

    @model_validator(mode="after")
    def check_profile(self) -> Self:
        if self.profile and self.auth != "subscription":
            raise ValueError(
                "Named profiles require native subscription authentication"
            )
        return self


class Member(Strict):
    role: Name
    model: Name


class Team(Strict):
    name: Name
    focus: Text
    members: list[Member] = Field(min_length=1)


class Limits(Strict):
    teams: int = Field(ge=1)
    agents: int = Field(ge=1)
    turns: Annotated[int, Field(ge=1, le=100000)] | Literal["unlimited"]
    parallel: Annotated[int, Field(ge=1)] | Literal["unlimited"] = 2
    evaluations: Annotated[int, Field(ge=1)] | Literal["auto"] | None = None
    evaluation_cpus: int | None = Field(default=None, ge=1)
    evaluation_memory_mb: int | None = Field(default=None, ge=1)
    supervisor_interval_seconds: int | None = Field(default=None, ge=1, le=86400)
    team_size: int | None = Field(default=None, ge=1)
    timeout_seconds: int = Field(default=120, ge=5, le=1800)
    evaluation_timeout_seconds: int | None = Field(default=None, ge=1, le=86400)
    interval_seconds: int = Field(default=10, ge=1, le=3600)


class Research(Strict):
    directions: list[Text] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len({d.casefold() for d in self.directions}) != len(self.directions):
            raise ValueError("Research directions must be distinct")
        return self


class Config(Strict):
    name: Text
    problem: Name = "scheduling"
    standings: Literal["shared", "run"] = "shared"
    limits: Limits
    models: dict[Name, Model]
    roles: dict[Name, Text]
    teams: list[Team] = Field(min_length=1)
    supervisor: Name | None = None
    research: Research | None = None

    def check_team(self, team: Team) -> None:
        if team.name.casefold() in {"global", "operator", "system", "supervisor"}:
            raise ValueError("Reserved team name")
        if self.limits.team_size and len(team.members) != self.limits.team_size:
            raise ValueError(f"Team requires exactly {self.limits.team_size} workers")
        roles: set[str] = set()
        models: set[str] = set()
        for member in team.members:
            if member.role not in self.roles or member.model not in self.models:
                raise ValueError("Unknown role or model")
            model = self.models[member.model].id.casefold()
            role = member.role.casefold()
            if role in roles or model in models:
                raise ValueError(
                    "Roles and underlying model IDs must be unique within a team"
                )
            roles.add(role)
            models.add(model)

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.supervisor and self.supervisor not in self.models:
            raise ValueError("Unknown supervisor model")
        if len({t.name.casefold() for t in self.teams}) != len(self.teams):
            raise ValueError("Duplicate team name")
        if (
            len(self.teams) > self.limits.teams
            or sum(len(t.members) for t in self.teams) > self.limits.agents
        ):
            raise ValueError("Initial teams exceed limits")
        for team in self.teams:
            self.check_team(team)
        return self

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls.model_validate(yaml.safe_load(path.read_text()))


class Post(Strict):
    kind: Literal["post"] = "post"
    target: Text = "global"
    text: Text


class Submit(Strict):
    kind: Literal["submit"]
    hypothesis: Text
    model_config = ConfigDict(str_strip_whitespace=False)
    candidate: JsonValue


class SubmitFiles(Strict):
    kind: Literal["submit_files"]
    hypothesis: Text
    parameters_json: str = Field(max_length=65536)
    files: list[str] = Field(min_length=1, max_length=64)


class Create(Strict):
    kind: Literal["create"]
    team: Team
    problem: Name | None = None


class Manage(Strict):
    kind: Literal["pause", "resume", "retire"]
    team: Name


class Spawn(Strict):
    kind: Literal["spawn"]
    team: Name
    member: Member


class Reply(Strict):
    kind: Literal["reply"]
    parent: int = Field(gt=0)
    text: Text


class Quiet(Strict):
    kind: Literal["quiet"]
