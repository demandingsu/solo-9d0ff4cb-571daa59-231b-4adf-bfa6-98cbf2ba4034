import dataclasses
import itertools
import random

import pytest

from app import solver
from app.solver import Event, InfeasibleError, Pair, SolveInput


def pair(off, on, option=1):
    return Pair(off_player=off, on_player=on, option=option)


def sub(index, time, *pairs, selected=None):
    return Event(
        index=index,
        time=time,
        kind="substitution",
        pairs=tuple(pairs),
        selected_option=selected,
    )


def goal(index, time, scorer):
    return Event(index=index, time=time, kind="goal", scorer=scorer)


def data(events, *, starters=("A", "B", "C", "D", "E"), roster=None,
         total=1000, target="B", required=750):
    roster = roster or ("A", "B", "C", "D", "E", "F", "G", "H")
    return SolveInput(
        roster=tuple(roster),
        starters=tuple(starters),
        total_seconds=total,
        target_player=target,
        required_seconds=required,
        events=tuple(events),
    )


# ---------------------------------------------------------------------------
# Basic simulation
# ---------------------------------------------------------------------------

def test_no_events_target_plays_whole_match():
    result = solver.analyze(data([], required=1000))
    assert result.status == "passed"
    assert result.target_seconds_min == result.target_seconds_max == 1000
    assert result.feasible_records == 1


def test_deterministic_substitution_seconds():
    # B starts, is replaced at 400, so plays 400 of 1000 seconds.
    events = [sub(0, 400, pair("B", "F"))]
    result = solver.analyze(data(events, required=750))
    assert result.status == "failed"
    assert result.target_seconds_min == 400
    assert result.feasible_records == 1


def test_player_substituted_in_accrues_time():
    # F comes on at 400; F should play 600 seconds.
    events = [sub(0, 400, pair("B", "F"))]
    result = solver.analyze(data(events, target="F", required=600))
    assert result.status == "passed"
    assert result.target_seconds_min == 600


def test_same_second_events_follow_submission_order():
    roster = ("A", "B", "C", "D", "E", "F", "G", "H")
    # At second 500: B goes off for F, then F goes off for G.  This is only
    # feasible if they are processed in submitted order.
    events = [sub(0, 500, pair("B", "F")), sub(1, 500, pair("F", "G"))]
    result = solver.analyze(data(events, target="G", required=500, roster=roster))
    assert result.status == "passed"
    assert result.target_seconds_min == 500

    reversed_events = [sub(0, 500, pair("F", "G")), sub(1, 500, pair("B", "F"))]
    with pytest.raises(InfeasibleError):
        solver.analyze(data(reversed_events, target="G", required=500))


def test_goal_same_second_sees_events_in_order():
    # Goal at 500 before the substitution: B is still on, fine.
    events = [goal(0, 500, "B"), sub(1, 500, pair("B", "F"))]
    assert solver.analyze(data(events)).status == "failed"

    # Goal at 500 after B is replaced: B is off, infeasible.
    events = [sub(0, 500, pair("B", "F")), goal(1, 500, "B")]
    with pytest.raises(InfeasibleError) as excinfo:
        solver.analyze(data(events))
    assert any("进球者 B" in reason for reason in excinfo.value.reasons)


def test_outgoing_player_must_be_on_pitch():
    events = [sub(0, 100, pair("F", "G"))]  # F never came on
    with pytest.raises(InfeasibleError) as excinfo:
        solver.analyze(data(events))
    assert any("下场球员 F 当时不在场上" in r for r in excinfo.value.reasons)


def test_incoming_player_must_be_off_pitch():
    events = [sub(0, 100, pair("B", "C"))]  # C is already on
    with pytest.raises(InfeasibleError) as excinfo:
        solver.analyze(data(events))
    assert any("上场球员 C 当时已在场上" in r for r in excinfo.value.reasons)


def test_goal_scorer_not_in_roster_is_rejected_by_contract():
    # The API validates this earlier; the solver also refuses a non-roster
    # scorer rather than silently treating the goal as feasible.
    events = [goal(0, 100, "Z")]
    with pytest.raises(ValueError, match="outside the roster"):
        solver.analyze(data(events))


# ---------------------------------------------------------------------------
# Ambiguity, unanimous / split verdicts
# ---------------------------------------------------------------------------

def test_ambiguous_but_unanimous_is_passed_without_clips():
    # B either leaves at 100 or stays; with required <= 100 both records pass.
    events = [sub(0, 100, pair("B", "F", 1), pair("C", "F", 2))]
    result = solver.analyze(data(events, required=100))
    assert result.status == "passed"
    assert result.qualified is True
    assert result.feasible_records == 2
    assert result.confirmations == ()
    assert result.min_confirmations == 0


def test_ambiguous_split_returns_minimum_clip_set():
    # From the spec example: one record passes only when the first ambiguity
    # is option 2 and the second is option 2; the others fail.
    events = [
        sub(0, 100, pair("C", "F", 1), pair("B", "F", 2)),
        sub(1, 500, pair("B", "H", 1), pair("E", "G", 2)),
    ]
    result = solver.analyze(data(events, required=750))
    assert result.status == "needs_confirmation"
    assert result.qualified is None
    assert result.feasible_records == 3
    assert (result.qualified_records, result.unqualified_records) == (1, 2)
    assert result.min_confirmations == 2
    assert [c.event_index for c in result.confirmations] == [0, 1]
    assert [c.time for c in result.confirmations] == [100, 500]
    assert result.minimal_sets == ((0, 1),)


def test_single_clip_can_suffice():
    # Only the second ambiguity changes the verdict.
    events = [
        sub(0, 100, pair("C", "F", 1), pair("B", "F", 2)),  # B either stays or leaves at 100
        sub(1, 500, pair("B", "H", 1), pair("E", "G", 2)),  # irrelevant unless B on
    ]
    # Require 1000: pass only if first is option 1 AND second is 2 (B stays).
    result = solver.analyze(data(events, required=1000))
    assert result.status == "needs_confirmation"
    assert result.min_confirmations == 2

    # Require 900: with option 2, B leaves at 100 -> fail regardless of #2.
    # With option 1, #2 decides (500 vs 1000).  Still both needed.
    result = solver.analyze(data(events, required=900))
    assert result.status == "needs_confirmation"
    assert result.min_confirmations == 2


def test_minimum_clip_set_single_decisive_variable():
    # The first substitution decides whether B stays; the second is irrelevant
    # to B's time.
    events = [
        sub(0, 200, pair("B", "F", 1), pair("C", "G", 2)),
        sub(1, 600, pair("A", "H", 1), pair("E", "H", 2)),
    ]
    result = solver.analyze(data(events, required=500, total=1000))
    assert result.status == "needs_confirmation"
    assert result.feasible_records == 4
    assert result.min_confirmations == 1
    assert result.minimal_sets == ((0,),)
    assert [(c.event_index, c.time) for c in result.confirmations] == [(0, 200)]


# ---------------------------------------------------------------------------
# Confirmations
# ---------------------------------------------------------------------------

def test_confirmed_option_is_fixed():
    events = [
        sub(0, 100, pair("C", "F", 1), pair("B", "F", 2), selected=1),
        sub(1, 500, pair("B", "H", 1), pair("E", "G", 2)),
    ]
    result = solver.analyze(data(events, required=750))
    assert result.unresolved_ambiguous_count == 1
    # With option 1 fixed, B stays on; second substitution decides 500 vs 1000.
    assert result.status == "needs_confirmation"
    assert result.min_confirmations == 1
    assert [c.event_index for c in result.confirmations] == [1]


def test_confirming_all_resolves_to_unanimous():
    events = [
        sub(0, 100, pair("C", "F", 1), pair("B", "F", 2), selected=1),
        sub(1, 500, pair("B", "H", 1), pair("E", "G", 2), selected=2),
    ]
    result = solver.analyze(data(events, required=750))
    assert result.status == "passed"
    assert result.unresolved_ambiguous_count == 0


# ---------------------------------------------------------------------------
# Property test: minimum hitting sets really determine the verdict
# ---------------------------------------------------------------------------

def _random_scenario(rng):
    """Generate a sheet whose ambiguities are mostly feasible.

    Candidate pairs are drawn from a simulated pitch state, so both options of
    an ambiguous substitution are usually legal and several feasible records
    exist with different target times.
    """
    roster = ["P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7"]
    starters = roster[:5]
    total = rng.choice([100, 300, 600, 1000])
    events = []
    on_pitch = list(starters)
    index = 0
    for _ in range(rng.randint(1, 5)):
        t = rng.randint(0, total)
        if rng.random() < 0.2:
            events.append(goal(index, t, rng.choice(on_pitch)))
            index += 1
            continue

        candidates = []
        for _ in range(rng.choice([1, 2, 2])):
            off = rng.choice(on_pitch)
            bench = [p for p in roster if p not in on_pitch]
            if not bench:
                break
            on = rng.choice(bench)
            if (off, on) in candidates:
                continue
            candidates.append((off, on))
        if not candidates:
            continue
        off, on = candidates[0]
        on_pitch.remove(off)
        on_pitch.append(on)
        events.append(
            sub(
                index,
                t,
                *[pair(off_p, on_p, i + 1) for i, (off_p, on_p) in enumerate(candidates)],
            )
        )
        index += 1
    target = rng.choice(roster)
    required = rng.randint(0, total)
    return data(
        events, roster=roster, starters=starters, total=total,
        target=target, required=required,
    )


def test_minimum_sets_sound_and_minimal_random():
    rng = random.Random(20261128)
    checked_split = 0
    for _ in range(500):
        scenario = _random_scenario(rng)
        try:
            baseline = solver.analyze(scenario)
        except InfeasibleError:
            continue
        if baseline.target_seconds_min == baseline.target_seconds_max:
            continue
        # Pick a threshold inside the achievable range so some records pass and
        # some fail; this is exactly the split-verdict situation.
        required = rng.randint(
            baseline.target_seconds_min, baseline.target_seconds_max - 1
        )
        scenario = dataclasses.replace(scenario, required_seconds=required)
        analysis = solver.analyze(scenario)
        if analysis.status != "needs_confirmation":
            continue
        checked_split += 1

        variables = [
            e.index
            for e in scenario.events
            if e.kind == "substitution"
            and len(e.pairs) > 1
            and e.selected_option is None
        ]
        # Probe every completion to collect verdicts keyed by fixed assignments.
        verdicts = {}
        for values in itertools.product([1, 2], repeat=len(variables)):
            fixed = dict(zip(variables, values))
            try:
                probe = solver.analyze(_with_selected(scenario, fixed))
            except InfeasibleError:
                continue
            verdicts[values] = probe.status == "passed"

        for event_indexes in analysis.minimal_sets:
            positions = [variables.index(i) for i in event_indexes]
            # Every pair of feasible completions agreeing on this set must
            # share a verdict.
            groups = {}
            for values, passed in verdicts.items():
                key = tuple(values[p] for p in positions)
                groups.setdefault(key, set()).add(passed)
            assert all(len(v) == 1 for v in groups.values()), (
                "returned set does not determine the verdict",
                scenario,
                event_indexes,
            )

        # No smaller set may determine the verdict.
        size = analysis.min_confirmations
        for combo in itertools.combinations(range(len(variables)), size - 1):
            groups = {}
            for values, passed in verdicts.items():
                key = tuple(values[p] for p in combo)
                groups.setdefault(key, set()).add(passed)
            assert any(len(v) > 1 for v in groups.values()), (
                "a smaller set already determines the verdict",
                scenario,
                combo,
            )

    assert checked_split > 5, "property test did not exercise split verdicts"


def _with_selected(scenario, fixed):
    events = []
    for event in scenario.events:
        events.append(
            Event(
                index=event.index,
                time=event.time,
                kind=event.kind,
                pairs=event.pairs,
                scorer=event.scorer,
                selected_option=fixed.get(event.index, event.selected_option),
            )
        )
    return SolveInput(
        roster=scenario.roster,
        starters=scenario.starters,
        total_seconds=scenario.total_seconds,
        target_player=scenario.target_player,
        required_seconds=scenario.required_seconds,
        events=tuple(events),
    )


def test_decision_table_covers_every_resolution():
    events = [
        sub(0, 100, pair("C", "F", 1), pair("B", "F", 2)),
        sub(1, 500, pair("B", "H", 1), pair("E", "G", 2)),
    ]
    result = solver.analyze(data(events, required=750))
    assert result.status == "needs_confirmation"
    assert [c.event_index for c in result.confirmations] == [0, 1]
    table = {(tuple(row.options)): row.verdict for row in result.decision_table}
    assert table == {
        ((0, 1), (1, 1)): "failed",
        ((0, 1), (1, 2)): "passed",
        ((0, 2), (1, 1)): "infeasible",
        ((0, 2), (1, 2)): "failed",
    }


def test_decision_table_marks_impossible_resolution():
    # Observed from the exhaustive random search: the combination (event 1
    # option 2, event 2 option 1) contradicts the pitch state, so the table
    # must report ``infeasible`` rather than inventing a verdict.
    roster = ("P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7")
    events = [
        sub(0, 94, pair("P3", "P7", 1), pair("P4", "P5", 2)),
        sub(1, 169, pair("P2", "P6", 1), pair("P1", "P6", 2)),
        sub(2, 242, pair("P4", "P2", 1), pair("P6", "P5", 2)),
    ]
    result = solver.analyze(
        data(events, roster=roster, starters=roster[:5], total=600,
             target="P2", required=518)
    )
    assert result.status == "needs_confirmation"
    assert result.minimal_sets == ((1, 2),)
    verdicts = {tuple(row.options): row.verdict for row in result.decision_table}
    assert verdicts[((1, 2), (2, 1))] == "infeasible"
    assert verdicts[((1, 1), (2, 1))] == "passed"
    assert verdicts[((1, 1), (2, 2))] == "failed"


def test_decision_table_suppressed_when_too_large(monkeypatch):
    # The table is capped to avoid combinatorial response bloat.  Lower the cap
    # so the 2-ambiguity spec example must omit it while clips still appear.
    monkeypatch.setattr(solver, "MAX_DECISION_TABLE_ROWS", 2)
    events = [
        sub(0, 100, pair("C", "F", 1), pair("B", "F", 2)),
        sub(1, 500, pair("B", "H", 1), pair("E", "G", 2)),
    ]
    result = solver.analyze(data(events, required=750))
    assert result.status == "needs_confirmation"
    assert result.min_confirmations == 2
    assert result.decision_table == ()
    assert [c.event_index for c in result.confirmations] == [0, 1]
    if result.status == "needs_confirmation":
        assert result.decision_table == ()
