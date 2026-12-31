"""The `seat_scores_v1` contract a grader declares inside its reward map."""

from __future__ import annotations

import math
from typing import Any

import pytest

from ge_cli_core.harbor.scoring import NoMainScore, main_score
from ge_cli_core.harbor.seat_scores import (
    SeatGrade,
    parse_seat_scores,
    team_rewards,
)

ROSTER = {"lead", "agent1", "agent 2", "Agent1", "véra", "a/b"}


def _trial(rewards: object, *steps: object) -> dict[str, Any]:
    """A trial record of its own reward map and one per step, as Harbor writes them."""

    def record(found: object) -> dict[str, Any]:
        """One verifier result, or none where the step was not graded."""
        return {"verifier_result": None if found is None else {"rewards": found}}

    return {**record(rewards), "step_results": [record(step) for step in steps] or None}


def _declared(**rewards: object) -> dict[str, object]:
    """A declared map; `s_` and `n_` stand for the two seat prefixes."""
    names = {"s": "seat_scores/", "n": "seat_not_used/"}
    seats = {names[k[0]] + k[2:]: v for k, v in rewards.items() if k[1:2] == "_"}
    team = {k: v for k, v in rewards.items() if k[1:2] != "_"}
    return {"reward": 0.5, "seat_scores_v1": 1, **team, **seats}


def test_an_undeclared_slash_name_stays_an_ordinary_dimension() -> None:
    """A grader from before the contract keeps every dimension it wrote."""
    old = {"reward": 0.5, "seat_scores/agent1": 0.2, "seat_not_used/lead": 1}
    assert team_rewards(old) == old
    assert parse_seat_scores(_trial(old), ROSTER) is None


def test_a_zero_a_score_and_a_not_used_seat_are_three_different_things() -> None:
    """0 stays a score, a marker holds no score, and an omitted seat has no row."""
    rewards = _declared(s_agent1=0, s_lead=0.8, n_Agent1=1)
    assert team_rewards(rewards) == {"reward": 0.5}
    found = parse_seat_scores(_trial(rewards), ROSTER)
    assert found is not None and (found.version, found.status, found.detail) == (
        "seat_scores_v1",
        "ok",
        None,
    )
    assert set(found.grades) == {
        SeatGrade("agent1", 0.0),
        SeatGrade("lead", 0.8),
        SeatGrade("Agent1", None),
    }


def test_seat_names_are_decoded_from_their_utf8_bytes() -> None:
    """A space, a slash and a letter outside ASCII each name their own seat."""
    rewards = {
        "seat_scores_v1": 1.0,
        "seat_scores/agent%202": -3,
        "seat_scores/v%C3%A9ra": 12.5,
        "seat_scores/a%2Fb": 1,
    }
    found = parse_seat_scores(_trial(rewards), ROSTER)
    assert found is not None
    assert {g.seat_name: g.score for g in found.grades} == {
        "agent 2": -3.0,
        "véra": 12.5,
        "a/b": 1.0,
    }


@pytest.mark.parametrize(
    "seats",
    [
        {"seat_scores/agent1": 1, "seat_scores/%61gent1": 1},
        {"seat_scores/agent1": 1, "seat_not_used/agent1": 1},
        {"seat_scores/agent1": 1, "seat_not_used/%61gent1": 1},
        {"seat_scores/AGENT1": 1},
        {"seat_scores/stranger": 1},
        {"seat_scores/": 1},
        {"seat_scores/agent 2": 1},
        {"seat_scores/a/b": 1},
        {"seat_scores/agent%2": 1},
        {"seat_scores/v%E9ra": 1},
        {"seat_not_used/agent1": 0},
        {"seat_not_used/agent1": 0.5},
        {"seat_not_used/agent1": True},
        {"seat_scores/agent1": True},
        {"seat_scores/agent1": None},
        {"seat_scores/agent1": "1"},
        {"seat_scores/agent1": math.nan},
        {"seat_scores/agent1": math.inf},
        {"seat_scores/agent1": 10**400},
        {"seat_scores_v1": 2},
        {"seat_scores_v1": True},
        {"seat_scores_v1": None},
    ],
    ids=str,
)
def test_one_bad_seat_makes_the_whole_declaration_malformed(
    seats: dict[str, object],
) -> None:
    """No seat is stored from a map with a fault, and the team score is untouched."""
    rewards = {"reward": 0.5, "seat_scores_v1": 1, "seat_scores/lead": 1, **seats}
    found = parse_seat_scores(_trial(rewards), ROSTER)
    assert found is not None and (found.status, found.grades) == ("malformed", ())
    assert found.detail and "stranger" not in found.detail
    assert team_rewards(rewards) == {"reward": 0.5}


def test_a_run_with_no_known_roster_has_unavailable_seat_scores() -> None:
    """Without the root's seats no name can be checked, which is no grader fault."""
    found = parse_seat_scores(_trial(_declared(s_agent1=1)), set())
    assert found is not None and (found.status, found.grades) == ("unavailable", ())


def test_a_mean_over_steps_keeps_only_seats_that_each_step_graded_alike() -> None:
    """Harbor's mean counts a missing key as 0, so a seat one step left out has none."""
    first = _declared(s_agent1=1, s_lead=0.5, n_Agent1=1, **{"s_agent%202": 1})
    second = _declared(s_agent1=0, n_lead=1, n_Agent1=1)
    root = {
        key: (first.get(key, 0) + second.get(key, 0)) / 2  # type: ignore[operator]
        for key in first | second
    }
    found = parse_seat_scores(_trial(root, first, second), ROSTER)
    assert found is not None and found.status == "ok"
    assert set(found.grades) == {SeatGrade("agent1", 0.5), SeatGrade("Agent1", None)}
    assert found.detail == "seats not graded alike in every step: 2"


def test_a_trial_map_without_a_seat_its_steps_score_is_malformed() -> None:
    """Harbor's mean has every step's keys, but an uploaded record may not."""
    steps = (_declared(s_agent1=1), _declared(s_agent1=0))
    found = parse_seat_scores(
        _trial({"reward": 1, "seat_scores_v1": 1}, *steps), ROSTER
    )
    assert found is not None and (found.status, found.grades) == ("malformed", ())


def test_a_bad_step_score_is_malformed_even_when_another_step_omits_the_seat() -> None:
    """A missing seat cannot hide an invalid score in a different step."""
    first = _declared(s_agent1=math.nan)
    last = _declared()
    root = _declared(s_agent1=0)
    found = parse_seat_scores(_trial(root, first, last), ROSTER)
    assert found is not None and (found.status, found.grades) == ("malformed", ())


def test_the_last_steps_own_map_is_read_as_the_trials() -> None:
    """The `final` strategy copies the last step, whatever earlier steps said."""
    first, last = {"reward": 0}, _declared(s_agent1=0.25)
    found = parse_seat_scores(_trial(last, first, last), ROSTER)
    assert found is not None
    assert (found.status, found.grades) == ("ok", (SeatGrade("agent1", 0.25),))


@pytest.mark.parametrize(
    "scores",
    [(None, 0), (1, None, 0.5)],
    ids=["zero last", "mean of three"],
)
def test_a_trial_map_that_may_be_the_mean_scores_no_seat_a_step_left_out(
    scores: tuple[float | None, ...],
) -> None:
    """The mean can equal the last step's map, and nothing records which one it is."""
    steps = [_declared(**({} if s is None else {"s_agent1": s})) for s in scores]
    for step in steps:
        step["seat_scores/lead"] = 1
    root = {
        key: sum(step.get(key, 0) for step in steps) / len(steps)  # type: ignore[misc]
        for key in steps[-1]
    }
    assert root == steps[-1]
    found = parse_seat_scores(_trial(root, *steps), ROSTER)
    assert found is not None
    assert (found.status, found.grades) == ("ok", (SeatGrade("lead", 1.0),))


@pytest.mark.parametrize("bad", ["1", 10**400], ids=["string", "huge"])
def test_a_copied_map_with_a_value_no_mean_can_hold_is_malformed(bad: object) -> None:
    """Asking whether the map is a mean never fails the grade."""
    last = _declared(s_agent1=bad)
    found = parse_seat_scores(_trial(last, _declared(s_agent1=1), last), ROSTER)
    assert found is not None and (found.status, found.grades) == ("malformed", ())


def test_two_seats_with_one_stored_name_are_malformed() -> None:
    """A name is checked as the run stores it, so neither seat can take the score."""

    def stored(name: str) -> str:
        """The stored name, as redaction leaves it."""
        return "lead" if name.startswith("key-") else name

    one, two = {"seat_scores/key-1": 1}, {"seat_scores/key-2": 0}
    found = parse_seat_scores(_trial(_declared(**one)), ROSTER, stored)
    assert found is not None and found.grades == (SeatGrade("lead", 1.0),)
    found = parse_seat_scores(_trial(_declared(**one, **two)), ROSTER, stored)
    assert found is not None and (found.status, found.grades) == ("malformed", ())


@pytest.mark.parametrize(
    ("root", "steps"),
    [
        ({"reward": 0.25, "seat_scores_v1": 0.5, "seat_scores/agent1": 0.5}, (None,)),
        ({"reward": 0.75, "seat_scores_v1": 0.5}, ({"reward": 1},)),
        ({"reward": 0.5, "seat_scores_v1": 0.5, "seat_scores/agent1": 0.5}, ()),
        (None, (None,)),
        ({"reward": 1}, ({"reward": 1},)),
    ],
    ids=[
        "ungraded step",
        "undeclared step",
        "step never run",
        "no trial map",
        "undeclared last step",
    ],
)
def test_a_step_without_a_declaration_leaves_the_trial_without_seat_scores(
    root: object, steps: tuple[object, ...]
) -> None:
    """A step that was never graded would otherwise count as a 0 for each seat."""
    found = parse_seat_scores(_trial(root, _declared(s_agent1=1), *steps), ROSTER)
    assert found is not None and (found.status, found.grades) == ("unavailable", ())


def test_seat_keys_are_never_the_main_score() -> None:
    """The one team dimension stays unambiguous, and seats alone are no score."""
    assert (
        main_score({"quality": 0.25, "seat_scores_v1": 1, "seat_scores/a": 1}) == 0.25
    )
    with pytest.raises(NoMainScore):
        main_score({"seat_scores_v1": 1})
