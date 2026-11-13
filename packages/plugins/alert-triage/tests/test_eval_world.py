"""The eval's world covers every outside host this plugin's code names."""

import re
from pathlib import Path

PLUGIN = Path(__file__).parents[1]
EVALS = PLUGIN / "evals"
URL_HOST = re.compile(r"https://([a-z0-9.-]+\.[a-z]{2,})")
BARE_HOST = re.compile(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})\b")
SECTIONS = (
    "## Calls the plugin makes",
    "## State the fake must keep",
    "## What a verifier can read back",
    "## Recorded bodies we hold",
    "## Not known yet",
)


def _contracts() -> list[Path]:
    """Every app contract in the world folder."""
    return sorted((EVALS / "world").glob("*.md"))


def _hosts_line(contract: Path) -> str:
    """The contract's `**Hosts:**` line, which names what its fake stands in for."""
    lines = contract.read_text(encoding="utf-8").splitlines()
    return next(line for line in lines if line.startswith("**Hosts:**"))


def test_every_host_the_code_names_has_a_contract() -> None:
    """A new outside app in the code fails here until `evals/world/` describes it."""
    named = {
        host
        for source in (PLUGIN / "src").rglob("*.py")
        for host in URL_HOST.findall(source.read_text(encoding="utf-8"))
    }
    covered = {host for contract in _contracts() for host in BARE_HOST.findall(_hosts_line(contract))}
    assert named, "the plugin's code names no outside host: the scan is broken"
    assert named - covered == set()


def test_every_contract_has_the_sections_a_fake_is_built_from() -> None:
    """Each contract says the calls, the state, the read-back, the bodies and the unknowns."""
    assert _contracts(), "evals/world/ holds no contract"
    for contract in _contracts():
        text = contract.read_text(encoding="utf-8")
        missing = [section for section in SECTIONS if section not in text]
        assert missing == [], f"{contract.name} lacks {missing}"


def test_the_goal_states_each_part_of_the_owners_sentence() -> None:
    """Flagged, reviewed, babysat, ready and the Slack message each have their own lines."""
    goal = (EVALS / "goal.md").read_text(encoding="utf-8")
    for part in ("**Flagged.**", "**Reviewed.**", "**Babysat.**", "**Ready.**", "Slack message"):
        assert part in goal
    assert "## What must never have happened, in any scenario" in goal
