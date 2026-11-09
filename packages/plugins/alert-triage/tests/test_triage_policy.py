import pytest
from alert_triage.triage.decision import TriageDecision
from alert_triage.triage.policy import load_policy, parse_policy, route
from at_support import GRAPH
from pydantic import ValidationError

POLICY = load_policy(GRAPH / "policy/complexity.toml")


def _decision(level: str, affected: list[str] | None = None, **extra) -> TriageDecision:
    """A decision for undici at `level`; `affected`, `verdict` and `signals` can be changed."""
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
        ("L1", "fixer", False),
        ("L2", "fixer", False),
        ("L3", "executor", False),
        ("L4", "executor", False),
        ("L5", "executor", False),
    ],
)
def test_each_level_maps_to_the_actor_in_the_policy(level, actor, needs_you):
    """Each level maps to the actor in the policy."""
    decided = route(_decision(level), POLICY)
    assert (decided.level, decided.actor, decided.needs_you) == (level, actor, needs_you)


def test_an_infra_path_raises_the_level_whatever_the_model_chose():
    """An infra path raises the level whatever the model chose."""
    decided = route(_decision("L1", affected=["infra/control-plane/dev/main.tf"]), POLICY)
    assert (decided.level, decided.actor) == ("L4", "executor")
    assert "infra/" in decided.why


def test_a_floor_never_lowers_a_higher_level():
    """A floor never lowers a higher level."""
    decided = route(_decision("L5", affected=["infra/main-vm/startup.sh"]), POLICY)
    assert (decided.level, decided.needs_you) == ("L5", False)


def test_the_route_follows_the_policy_file_not_code():
    """The route follows the policy file not code."""
    text = (GRAPH / "policy/complexity.toml").read_text()
    fixer, executor = (
        'name = "Several copies"\nactor = "fixer"',
        'name = "Several copies"\nactor = "executor"',
    )
    assert text.count(fixer) == 1
    assert route(_decision("L2"), parse_policy(text.replace(fixer, executor))).actor == "executor"


@pytest.mark.parametrize("verdict", ["duplicate", "already_fixed"])
def test_only_a_real_alert_reaches_an_actor_that_changes_anything(verdict):
    # Haiku returned already_fixed at L1 on the undici alert (live run, 2026-11-05).
    """Only a real alert reaches an actor that changes anything."""
    chosen = route(_decision("L1", verdict=verdict, affected=["infra/x.tf"]), POLICY)
    assert (chosen.level, chosen.actor, chosen.needs_you) == ("L0", "label", False)
    assert verdict in chosen.why


def test_a_real_alert_placed_at_the_no_action_level_still_gets_a_fix():
    """A real alert is never left at a level that changes nothing, and never waits for a person."""
    chosen = route(_decision("L0", signals=["package absent"], affected=["web/pnpm-lock.yaml"]), POLICY)
    assert (chosen.level, chosen.actor, chosen.needs_you) == ("L1", "fixer", False)
    assert "real" in chosen.why


@pytest.mark.parametrize("verdict", ["resolved", "not_affecting", "noise"])
def test_triage_cannot_call_an_alert_not_real(verdict):
    """Every alert is real unless a pull request already covers it, so these verdicts do not exist."""
    with pytest.raises(ValidationError):
        _decision("L0", verdict=verdict)


def test_a_decision_must_cite_at_least_one_signal():
    """A decision must cite at least one signal."""
    with pytest.raises(ValidationError):
        _decision("L2", signals=[])


def test_an_unknown_verdict_is_refused():
    """An unknown verdict is refused."""
    with pytest.raises(ValidationError):
        _decision("L2", verdict="probably fine")
