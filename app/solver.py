"""Combinatorial solver for the substitution-sheet verification problem.

Model
-----
* The match runs from second ``0`` to ``total_seconds`` (inclusive end).
* Every event has a whole-second timestamp.  Events are replayed in
  chronological order; events sharing a timestamp are replayed in the order in
  which they were submitted (the order of the incoming list).
* A player's played time is the sum of the lengths of the intervals during
  which they were on the pitch.
* A substitution entry normally has one candidate ``(off, on)`` pair.  At most
  eight entries may have two candidate pairs, meaning exactly one of the two
  pairs actually happened.  A *feasible record* picks one pair for every such
  ambiguous entry and satisfies all constraints.
* Constraints: the outgoing player must be on the pitch just before the
  substitution, the incoming player must be off it, and a goal scorer must be
  on the pitch when the goal is processed.

If every feasible record yields the same pass/fail answer, that answer is
returned.  Otherwise the solver computes a minimum-cardinality set of
ambiguous entries whose resolution determines the answer, regardless of how
the remaining ambiguous entries resolve.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Iterable


@dataclass(frozen=True)
class Pair:
    """One candidate pair for a substitution.  ``option`` is 1-based."""

    off_player: str
    on_player: str
    option: int


@dataclass(frozen=True)
class Event:
    """A goal or a substitution, identified by its position in the request."""

    index: int
    time: int
    kind: str  # "substitution" | "goal"
    pairs: tuple[Pair, ...] = ()
    scorer: str | None = None
    #: Set after the assistant confirms which candidate pair really happened.
    selected_option: int | None = None


@dataclass(frozen=True)
class SolveInput:
    roster: tuple[str, ...]
    starters: tuple[str, ...]
    total_seconds: int
    target_player: str
    required_seconds: int
    events: tuple[Event, ...]


@dataclass(frozen=True)
class FeasibleRecord:
    choices: tuple[int, ...]  # 1-based option selected for each open ambiguity
    target_seconds: int
    qualified: bool


@dataclass(frozen=True)
class Confirmation:
    event_index: int
    substitution_number: int
    time: int
    candidates: tuple[Pair, ...]


@dataclass(frozen=True)
class DecisionRow:
    """One resolution of a determining set and the verdict it implies."""

    options: tuple[tuple[int, int], ...]  # (event_index, option)
    verdict: str  # "passed" | "failed" | "infeasible"


@dataclass
class Analysis:
    status: str  # "passed" | "failed" | "needs_confirmation"
    qualified: bool | None
    target_seconds_min: int
    target_seconds_max: int
    feasible_records: int
    qualified_records: int
    unqualified_records: int
    min_confirmations: int
    confirmations: tuple[Confirmation, ...]
    ambiguous_events: tuple[Confirmation, ...]  # every still-unresolved ambiguity
    minimal_sets: tuple[tuple[int, ...], ...]  # event indexes
    decision_table: tuple[DecisionRow, ...]
    ambiguous_substitution_count: int
    unresolved_ambiguous_count: int


MAX_DECISION_TABLE_ROWS = 16


class InfeasibleError(Exception):
    """Raised when not a single feasible record exists."""

    def __init__(self, reasons: Iterable[str]):
        self.reasons = list(reasons)
        super().__init__("no feasible record")


def _prepare(events: tuple[Event, ...]) -> tuple[list[Event], dict[int, int]]:
    """Return chronologically ordered events and 1-based substitution numbers.

    ``sorted`` is stable, so same-second events keep their submitted order.
    Substitutions are numbered in the order they are replayed.
    """
    ordered = sorted(events, key=lambda e: (e.time, e.index))
    sub_no: dict[int, int] = {}
    n = 0
    for event in ordered:
        if event.kind == "substitution":
            n += 1
            sub_no[event.index] = n
    return ordered, sub_no


def _simulate(
    data: SolveInput,
    ordered: list[Event],
    sub_no: dict[int, int],
    choices: dict[int, int],
) -> tuple[dict[str, int] | None, str | None]:
    """Replay the timeline for one complete choice of candidate pairs."""
    on_pitch = set(data.starters)
    played = {player: 0 for player in data.roster}
    last_time = 0

    for event in ordered:
        delta = event.time - last_time
        if delta:
            for player in on_pitch:
                played[player] += delta
        last_time = event.time

        if event.kind == "goal":
            if event.scorer not in on_pitch:
                return None, f"第 {event.time} 秒的进球者 {event.scorer} 当时不在场上"
            continue

        number = sub_no[event.index]
        if event.selected_option is not None:
            option_number = event.selected_option
        elif len(event.pairs) == 1:
            option_number = event.pairs[0].option
        else:
            option_number = choices.get(event.index, event.pairs[0].option)
        pair = next((p for p in event.pairs if p.option == option_number), None)
        if pair is None:  # defensive: should have been validated earlier
            return None, f"换人 #{number} 的候选选项 {option_number} 不存在"

        if pair.off_player not in on_pitch:
            return None, (
                f"换人 #{number}（第 {event.time} 秒）：下场球员 "
                f"{pair.off_player} 当时不在场上"
            )
        if pair.on_player in on_pitch:
            return None, (
                f"换人 #{number}（第 {event.time} 秒）：上场球员 "
                f"{pair.on_player} 当时已在场上"
            )
        on_pitch.remove(pair.off_player)
        on_pitch.add(pair.on_player)

    delta = data.total_seconds - last_time
    if delta:
        for player in on_pitch:
            played[player] += delta

    return played, None


def _minimum_sets(
    variables: list[Event],
    passes: list[FeasibleRecord],
    fails: list[FeasibleRecord],
) -> list[int]:
    """Return every minimum hitting set as a bit mask over ``variables``.

    A set S determines the answer iff every pass/fail pair of feasible records
    differs on at least one variable in S.  So S must hit every "difference
    set" between a passing and a failing record.
    """
    diff_masks: set[int] = set()
    for passing in passes:
        for failing in fails:
            mask = 0
            for i, (a, b) in enumerate(zip(passing.choices, failing.choices)):
                if a != b:
                    mask |= 1 << i
            # A pass/fail pair always differs somewhere, but stay defensive.
            if mask:
                diff_masks.add(mask)

    if not diff_masks:  # cannot happen when both outcomes are present
        return [0]

    count = len(variables)
    ordered_masks = sorted(
        range(1 << count), key=lambda m: (bin(m).count("1"), m)
    )
    minimum_size: int | None = None
    result: list[int] = []
    for mask in ordered_masks:
        size = bin(mask).count("1")
        if minimum_size is not None and size > minimum_size:
            break
        if all(mask & diff for diff in diff_masks):
            minimum_size = size
            result.append(mask)
    return result


def _validate(data: SolveInput) -> None:
    roster = set(data.roster)
    starters = set(data.starters)
    if not starters <= roster:
        raise ValueError("首发球员必须都在名单中")
    if data.target_player not in roster:
        raise ValueError("待核球员必须在名单中")
    if data.total_seconds < 0:
        raise ValueError("total_seconds must be non-negative")
    if data.required_seconds < 0:
        raise ValueError("required_seconds must be non-negative")

    for event in data.events:
        if not 0 <= event.time <= data.total_seconds:
            raise ValueError(
                f"event {event.index} time {event.time} is outside the match"
            )
        if event.kind == "substitution":
            if not event.pairs:
                raise ValueError(f"event {event.index} has no candidate pair")
            if event.selected_option is not None and not (
                1 <= event.selected_option <= len(event.pairs)
            ):
                raise ValueError(
                    f"event {event.index} has invalid selected option "
                    f"{event.selected_option}"
                )
        elif event.kind == "goal":
            if event.scorer not in roster:
                raise ValueError(
                    f"event {event.index} has a scorer outside the roster"
                )
            if event.pairs:
                raise ValueError(
                    f"event {event.index} is a goal but carries substitution pairs"
                )
        else:
            raise ValueError(f"event {event.index} has unknown kind {event.kind!r}")


def _decision_table(
    data: SolveInput,
    ordered: list[Event],
    sub_no: dict[int, int],
    variables: list[Event],
    chosen: list[Event],
    open_choices: list[dict[int, int]],
) -> tuple[DecisionRow, ...]:
    """Resolve only the determining set; summarise verdicts across the rest.

    Each row fixes one combination of options for ``chosen`` and reports the
    verdict shared by every completion of the remaining ambiguities.  If a
    completion is infeasible it is ignored; a row with no feasible completion
    is reported as ``infeasible``.
    """
    if 2 ** len(chosen) > MAX_DECISION_TABLE_ROWS:
        # Keep the response small; the authoritative clips are still returned.
        return ()

    domains = [range(1, len(event.pairs) + 1) for event in chosen]
    rows: list[DecisionRow] = []
    for combination in product(*domains):
        fixed = {event.index: option for event, option in zip(chosen, combination)}
        verdicts: set[bool] = set()
        any_feasible = False
        for base in open_choices:
            choices = dict(base)
            choices.update(fixed)
            played, _ = _simulate(data, ordered, sub_no, choices)
            if played is None:
                continue
            any_feasible = True
            verdicts.add(played[data.target_player] >= data.required_seconds)
        if not any_feasible:
            verdict = "infeasible"
        elif len(verdicts) != 1:
            # Should be impossible: the set is determining by construction.
            verdict = "passed" if True in verdicts else "failed"
        else:
            verdict = "passed" if verdicts.pop() else "failed"
        rows.append(
            DecisionRow(
                options=tuple(
                    (event.index, option)
                    for event, option in zip(chosen, combination)
                ),
                verdict=verdict,
            )
        )
    return tuple(rows)


def analyze(data: SolveInput) -> Analysis:
    """Enumerate all feasible records and derive the verification answer."""
    ordered, sub_no = _prepare(data.events)
    _validate(data)

    ambiguous_total = sum(
        1
        for event in data.events
        if event.kind == "substitution" and len(event.pairs) > 1
    )
    variables = [
        event
        for event in data.events
        if event.kind == "substitution"
        and len(event.pairs) > 1
        and event.selected_option is None
    ]
    domains = [range(1, len(event.pairs) + 1) for event in variables]

    feasible: list[FeasibleRecord] = []
    reasons: list[str] = []
    for combination in product(*domains):
        choices = {
            event.index: option
            for event, option in zip(variables, combination)
        }
        played, reason = _simulate(data, ordered, sub_no, choices)
        if played is None:
            if reason and reason not in reasons and len(reasons) < 5:
                reasons.append(reason)
            continue
        seconds = played[data.target_player]
        feasible.append(
            FeasibleRecord(
                choices=tuple(combination),
                target_seconds=seconds,
                qualified=seconds >= data.required_seconds,
            )
        )

    if not feasible:
        if not reasons:
            reasons.append("没有任何一组候选选项能同时满足换人和进球约束")
        raise InfeasibleError(reasons)

    passing = [record for record in feasible if record.qualified]
    failing = [record for record in feasible if not record.qualified]
    seconds_values = [record.target_seconds for record in feasible]
    seconds_min, seconds_max = min(seconds_values), max(seconds_values)

    if not failing:
        status: str = "passed"
        qualified: bool | None = True
        minimum_masks: list[int] = []
    elif not passing:
        status = "failed"
        qualified = False
        minimum_masks = []
    else:
        status = "needs_confirmation"
        qualified = None
        minimum_masks = _minimum_sets(variables, passing, failing)

    if status == "needs_confirmation":
        # Render a canonical set (smallest mask) plus all alternatives.
        canonical = min(minimum_masks)
        chosen_variables = [variables[i] for i in range(len(variables)) if canonical & (1 << i)]
        confirmations = tuple(
            Confirmation(
                event_index=event.index,
                substitution_number=sub_no[event.index],
                time=event.time,
                candidates=event.pairs,
            )
            for event in sorted(chosen_variables, key=lambda e: (e.time, e.index))
        )
        minimal_sets = tuple(
            tuple(
                variables[i].index
                for i in range(len(variables))
                if mask & (1 << i)
            )
            for mask in sorted(minimum_masks, key=lambda m: (bin(m).count("1"), m))
        )
        min_confirmations = min(
            bin(mask).count("1") for mask in minimum_masks
        )
        chosen_ids = {event.index for event in chosen_variables}
        ordered_chosen = [
            event for event in sorted(chosen_variables, key=lambda e: (e.time, e.index))
        ]
        open_choices = [
            {
                event.index: option
                for event, option in zip(variables, combination)
                if event.index not in chosen_ids
            }
            for combination in product(*domains)
        ]
        decision_table = _decision_table(
            data, ordered, sub_no, variables, ordered_chosen, open_choices
        )
    else:
        confirmations = ()
        minimal_sets = ()
        min_confirmations = 0
        decision_table = ()

    ambiguous_events = tuple(
        Confirmation(
            event_index=event.index,
            substitution_number=sub_no[event.index],
            time=event.time,
            candidates=event.pairs,
        )
        for event in sorted(variables, key=lambda e: e.index)
    )

    return Analysis(
        status=status,
        qualified=qualified,
        target_seconds_min=seconds_min,
        target_seconds_max=seconds_max,
        feasible_records=len(feasible),
        qualified_records=len(passing),
        unqualified_records=len(failing),
        min_confirmations=min_confirmations,
        confirmations=confirmations,
        ambiguous_events=ambiguous_events,
        minimal_sets=minimal_sets,
        decision_table=decision_table,
        ambiguous_substitution_count=ambiguous_total,
        unresolved_ambiguous_count=len(variables),
    )
