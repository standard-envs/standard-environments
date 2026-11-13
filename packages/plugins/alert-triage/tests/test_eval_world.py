"""The eval's world has a contract for every outside host this plugin's files name."""

import re
from pathlib import Path

PLUGIN = Path(__file__).parents[1]
EVALS = PLUGIN / "evals"
# A host held in a variable or put together at run time is not seen by this scan.
URL_HOST = re.compile(r"https?://([a-z0-9.-]+\.[a-z]{2,})")
SCANNED = {".py", ".toml", ".md", ".sh", ".json", ".txt"}
FAKED = "**Fake answers for:**"
SECTIONS = (
    "## Calls the plugin makes",
    "## State the fake must keep",
    "## What a verifier can read back",
    "## Recorded bodies we hold",
    "## Not known yet",
)
# Hosts the files name and nothing requests. A new call to one must leave this table.
NAMED_NOT_REQUESTED = {
    "www.googleapis.com": "only inside Google scope names",
    "dev.standardenvs.com": "links the plugin writes into Slack and gives as a redirect",
}


def _contracts() -> list[Path]:
    """Every app contract in the world folder."""
    return sorted((EVALS / "world").glob("*.md"))


def _faked_hosts(contract: Path) -> set[str]:
    """The hosts a contract's fake answers for: its one `FAKED` line, `none` or a list."""
    lines = contract.read_text(encoding="utf-8").splitlines()
    found = [line.removeprefix(FAKED) for line in lines if line.startswith(FAKED)]
    assert len(found) == 1, f"{contract.name} needs exactly one '{FAKED}' line"
    hosts = {host.strip(" `.") for host in found[0].split(",")}
    return set() if hosts == {"none"} else hosts


def test_every_host_the_plugin_names_has_a_contract() -> None:
    """A new outside host in the plugin's files fails here until a contract's fake has it."""
    files = [*(PLUGIN / "src").rglob("*"), PLUGIN / "plugin.toml"]
    named = {
        host
        for file in files
        if file.is_file() and file.suffix in SCANNED
        for host in URL_HOST.findall(file.read_text(encoding="utf-8"))
    }
    faked = {host for contract in _contracts() for host in _faked_hosts(contract)}
    assert named, "the plugin's files name no outside host: the scan is broken"
    assert named - faked - set(NAMED_NOT_REQUESTED) == set()
    assert faked & set(NAMED_NOT_REQUESTED) == set()


def test_every_contract_has_the_sections_a_fake_is_built_from() -> None:
    """Each contract has the calls, the state, the read-back, the bodies and the unknowns."""
    assert _contracts(), "evals/world/ holds no contract"
    for contract in _contracts():
        lines = contract.read_text(encoding="utf-8").splitlines()
        missing = [section for section in SECTIONS if section not in lines]
        assert missing == [], f"{contract.name} lacks the heading lines {missing}"


def test_the_goal_states_each_part_of_the_owners_sentence() -> None:
    """Flagged, reviewed, babysat, ready and the Slack message each have their own lines."""
    goal = (EVALS / "goal.md").read_text(encoding="utf-8")
    parts = ("**Flagged.**", "**Reviewed.**", "**Babysat.**", "**Ready.**", "Slack message")
    for part in parts:
        assert part in goal
    assert "## What must never have happened, in any scenario" in goal.splitlines()
