import pytest
from alert_triage.triage.decision import TriageDecision
from alert_triage.triage.policy import load_policy, parse_policy, route
from at_support import GRAPH
from pydantic import ValidationError

POLICY = load_policy(GRAPH / "policy/complexity.toml")


def _decision(level: str, affected: list[str] | None = None, **extra) -> TriageDecision:
    return TriageDecision(
        verdict=extra.get("verdict", "real"),
        severity="critical",
        level=level,
        signals=extra.get("signals", ["several lockfiles"]),
        affected=affected or ["web/pnpm-lock.yaml"],
        packages=["undici"],
        reason="Two copies below the fixed release.",
    )


@pytest.mark.parametrize(
    ("level", "actor", "needs_you"),
    [
        ("L0", "label", False),
        ("L1", "fixer", False),
        ("L2", "fixer", False),
        ("L3", "executor", False),
        ("L4", "executor", False),
        ("L5", "executor", False),
    ],
)
def test_each_level_maps_to_the_actor_in_the_policy(level, actor, needs_you):
    decided = route(_decision(level), POLICY)
    assert (decided.level, decided.actor, decided.needs_you) == (level, actor, needs_you)


def test_an_infra_path_raises_the_level_whatever_the_model_chose():
    decided = route(_decision("L1", affected=["infra/control-plane/dev/main.tf"]), POLICY)
    assert (decided.level, decided.actor) == ("L4", "executor")
    assert "infra/" in decided.why


def test_a_floor_never_lowers_a_higher_level():
    decided = route(_decision("L5", affected=["infra/main-vm/startup.sh"]), POLICY)
    assert (decided.level, decided.needs_you) == ("L5", False)


def test_the_route_follows_the_policy_file_not_code():
    text = (GRAPH / "policy/complexity.toml").read_text()
    fixer, executor = (
        'name = "Several copies"\nactor = "fixer"',
        'name = "Several copies"\nactor = "executor"',
    )
    assert text.count(fixer) == 1
    assert route(_decision("L2"), parse_policy(text.replace(fixer, executor))).actor == "executor"


@pytest.mark.parametrize("verdict", ["resolved", "duplicate", "already_fixed", "not_affecting", "noise"])
def test_only_a_real_alert_reaches_an_actor_that_changes_anything(verdict):
    # Haiku returned already_fixed at L1 on the undici alert (live run, 2026-11-05).
    chosen = route(_decision("L1", verdict=verdict, affected=["infra/x.tf"]), POLICY)
    assert (chosen.level, chosen.actor, chosen.needs_you) == ("L0", "label", False)
    assert verdict in chosen.why


def test_a_decision_must_cite_at_least_one_signal():
    with pytest.raises(ValidationError):
        _decision("L2", signals=[])


def test_an_unknown_verdict_is_refused():
    with pytest.raises(ValidationError):
        _decision("L2", verdict="probably fine")
