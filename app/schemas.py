"""Pydantic request/response models for the verification API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_PLAYERS = 12
MAX_SUBSTITUTIONS = 16
MAX_AMBIGUOUS = 8
MAX_SECONDS = 86_400


def _clean_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("球员姓名不能为空")
    if len(value) > 64:
        raise ValueError("球员姓名不能超过 64 个字符")
    return value


class PairIn(BaseModel):
    """One candidate off/on pair for a substitution."""

    model_config = ConfigDict(extra="forbid")

    off_player: str = Field(description="下场球员（换人前必须在场上）")
    on_player: str = Field(description="上场球员（换人前必须在场下）")

    @field_validator("off_player", "on_player")
    @classmethod
    def clean(cls, value: str) -> str:
        return _clean_name(value)

    @model_validator(mode="after")
    def check_distinct(self) -> "PairIn":
        if self.off_player == self.on_player:
            raise ValueError("同一候选对中的下场与上场球员不能相同")
        return self


class EventIn(BaseModel):
    """A substitution or an own-team goal, processed by whole second."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["substitution", "goal"] = Field(
        description="substitution=换人，goal=本队进球"
    )
    time: int = Field(
        ge=0, le=MAX_SECONDS, description="发生的整秒时刻（从 0 开始）"
    )
    pairs: list[PairIn] = Field(
        default_factory=list,
        max_length=2,
        description="换人候选：1 对确定候选，或 2 对名字不清的二选一候选",
    )
    scorer: str | None = Field(default=None, description="进球球员（仅 goal）")

    @field_validator("scorer")
    @classmethod
    def clean_scorer(cls, value: str | None) -> str | None:
        return _clean_name(value) if value is not None else None

    @model_validator(mode="after")
    def check_shape(self) -> "EventIn":
        if self.kind == "substitution":
            if not 1 <= len(self.pairs) <= 2:
                raise ValueError("每笔换人必须填写 1 对或 2 对候选球员")
            if self.scorer is not None:
                raise ValueError("换人事件不能填写进球者")
        else:
            if self.pairs:
                raise ValueError("进球事件不能填写换人候选")
            if self.scorer is None:
                raise ValueError("进球事件必须填写进球者")
        return self


class SubmissionCreate(BaseModel):
    """Full substitution sheet plus the verification question."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "roster": ["A", "B", "C", "D", "E", "F", "G", "H"],
                "starters": ["A", "B", "C", "D", "E"],
                "total_seconds": 1000,
                "target_player": "B",
                "required_seconds": 750,
                "events": [
                    {
                        "kind": "substitution",
                        "time": 100,
                        "pairs": [
                            {"off_player": "C", "on_player": "F"},
                            {"off_player": "B", "on_player": "F"},
                        ],
                    },
                    {
                        "kind": "substitution",
                        "time": 500,
                        "pairs": [
                            {"off_player": "B", "on_player": "H"},
                            {"off_player": "E", "on_player": "G"},
                        ],
                    },
                ],
            }
        },
    )

    roster: list[str] = Field(
        min_length=1, max_length=MAX_PLAYERS, description="球员名单，最多 12 人"
    )
    starters: list[str] = Field(
        min_length=1, max_length=MAX_PLAYERS, description="首发球员，必须是名单子集"
    )
    total_seconds: int = Field(
        ge=1, le=MAX_SECONDS, description="比赛总秒数"
    )
    target_player: str = Field(description="待核球员，必须在名单中")
    required_seconds: int = Field(
        ge=0, le=MAX_SECONDS, description="达标所需的上场秒数"
    )
    events: list[EventIn] = Field(
        default_factory=list,
        description="按提交顺序给出换人与本队进球；同秒事件按此顺序处理",
    )

    @field_validator("roster", "starters")
    @classmethod
    def clean_names(cls, values: list[str]) -> list[str]:
        return [_clean_name(value) for value in values]

    @field_validator("target_player")
    @classmethod
    def clean_target(cls, value: str) -> str:
        return _clean_name(value)

    @model_validator(mode="after")
    def check_limits(self) -> "SubmissionCreate":
        errors: list[str] = []
        roster = self.roster
        starters = self.starters

        if len(set(roster)) != len(roster):
            errors.append("球员名单中存在重复姓名")
        if len(set(starters)) != len(starters):
            errors.append("首发名单中存在重复姓名")
        unknown_starters = [name for name in starters if name not in set(roster)]
        if unknown_starters:
            errors.append(f"首发球员不在名单中：{', '.join(unknown_starters)}")
        if self.target_player not in set(roster):
            errors.append(f"待核球员 {self.target_player} 不在名单中")

        substitutions = [e for e in self.events if e.kind == "substitution"]
        if len(substitutions) > MAX_SUBSTITUTIONS:
            errors.append(
                f"换人最多 {MAX_SUBSTITUTIONS} 笔，当前 {len(substitutions)} 笔"
            )
        ambiguous = [e for e in substitutions if len(e.pairs) == 2]
        if len(ambiguous) > MAX_AMBIGUOUS:
            errors.append(
                f"最多 {MAX_AMBIGUOUS} 笔换人可以各填两对候选，"
                f"当前 {len(ambiguous)} 笔"
            )

        roster_set = set(roster)
        for index, event in enumerate(self.events):
            label = f"事件 #{index + 1}"
            if event.time > self.total_seconds:
                errors.append(
                    f"{label} 的时刻 {event.time} 秒超过比赛总时长 "
                    f"{self.total_seconds} 秒"
                )
            if event.kind == "goal":
                if event.scorer not in roster_set:
                    errors.append(f"{label} 的进球者 {event.scorer} 不在名单中")
                continue
            seen: set[tuple[str, str]] = set()
            for pair in event.pairs:
                key = (pair.off_player, pair.on_player)
                if key in seen:
                    errors.append(f"{label} 中存在重复的候选球员对")
                seen.add(key)
                for role, name in (
                    ("下场球员", pair.off_player),
                    ("上场球员", pair.on_player),
                ):
                    if name not in roster_set:
                        errors.append(f"{label} 的{role} {name} 不在名单中")

        if errors:
            raise ValueError("；".join(errors))
        return self


class PairOut(BaseModel):
    option: int
    off_player: str
    on_player: str


class EventOut(BaseModel):
    index: int = Field(description="事件在提交列表中的位置，补记时使用")
    kind: Literal["substitution", "goal"]
    time: int
    scorer: str | None = None
    selected_option: int | None = Field(
        default=None, description="已补记的确定候选选项，未补记为 null"
    )
    pairs: list[PairOut] = Field(default_factory=list)


class ClipCandidate(BaseModel):
    option: int
    off_player: str
    on_player: str


class Clip(BaseModel):
    event_index: int
    substitution_number: int = Field(description="第几笔换人（从 1 开始）")
    time: int = Field(description="回看时刻（整秒）")
    label: str
    candidates: list[ClipCandidate]


class MinimalSet(BaseModel):
    size: int
    event_indexes: list[int]
    times: list[int]


class DecisionRowOut(BaseModel):
    options: list[dict[str, int]] = Field(
        description="本次假设的候选选项，形如 [{event_index, option}]"
    )
    verdict: Literal["passed", "failed", "infeasible"] = Field(
        description="该假设下无论其他模糊换人如何取值都成立的结论"
    )


class Counts(BaseModel):
    feasible_records: int
    qualified_records: int
    unqualified_records: int
    ambiguous_substitutions: int
    unresolved_ambiguous_substitutions: int


class ResultOut(BaseModel):
    status: Literal["passed", "failed", "needs_confirmation"]
    qualified: bool | None = Field(
        default=None, description="status 为 needs_confirmation 时为 null"
    )
    target_player: str
    required_seconds: int
    target_seconds_min: int
    target_seconds_max: int
    counts: Counts
    message: str
    min_confirmations: int = Field(
        default=0, description="判定结论至少需要核实的换人笔数"
    )
    clips: list[Clip] = Field(
        default_factory=list, description="一次交给助教回看的最小片段集合"
    )
    alternative_sets: list[MinimalSet] = Field(
        default_factory=list,
        description="其他同样最小的核实方案；任选一组即可",
    )
    decision_table: list[DecisionRowOut] = Field(
        default_factory=list,
        description="针对最小片段各候选组合的结论表；任意一组结果都能直接判定",
    )


class SubmissionOut(BaseModel):
    id: str
    created_at: str
    updated_at: str
    revision: int
    status: Literal["passed", "failed", "needs_confirmation"]
    total_seconds: int
    roster: list[str]
    starters: list[str]
    target_player: str
    required_seconds: int
    events: list[EventOut]
    result: ResultOut


class SubmissionSummary(BaseModel):
    id: str
    created_at: str
    updated_at: str
    revision: int
    status: Literal["passed", "failed", "needs_confirmation"]
    total_seconds: int
    target_player: str
    required_seconds: int


class ConfirmationIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"example": {"event_index": 0, "option": 1}},
    )

    event_index: int = Field(
        ge=0, description="要补记的换人事件下标（见提交结果 events[].index）"
    )
    option: int = Field(ge=1, le=2, description="确定发生的候选选项，从 1 开始")
