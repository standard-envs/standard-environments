"""The eval's world has a contract for every outside host this plugin's files name."""

import json
import re
import tomllib
from email.utils import parseaddr
from pathlib import Path

PLUGIN = Path(__file__).parents[1]
EVALS = PLUGIN / "evals"
# Any literal host after a scheme in either case and past any `user@`: a name, one label, an IP.
# A host held in a variable or put together at run time is not seen by this scan.
URL_HOST = re.compile(r"(?i)https?://(?:[^/?#\s\"'@]*@)?(\[[0-9a-f:.]+\]|[a-z0-9.-]+)")
SCANNED = {".py", ".toml", ".md", ".sh", ".json", ".txt"}
FAKED = "**Fake answers for:**"
SECTIONS = (
    "## Calls the plugin makes",
    "## State the fake must keep",
    "## What a verifier can read back",
    "## Recorded bodies we hold",
    "## Not known yet",
)
# The end a case may name, with the section of goal.md that describes it.
GOALS = {
    "ready": "## When the alert is real and the repository needs a change",
    "no_change": "## When the alert needs no change",
    "needs_you": "## When the agent cannot finish",
}
# Every key a case may hold, by table; a key outside these fails, so a typo cannot pass unread.
CASE_KEYS = {
    "case": {"origin", "goal", "blocker", "alert", "repository", "fix", "world"},
    "alert": {"source", "ref", "email", "policy", "logger", "state", "fired_again", "package", "template"},
    "repository": {"commit", "on_top"},
    "fix": {"paths", "notes", "patch"},
    "world": {
        "gate",
        "codex",
        "failing_test",
        "failing_test_source",
        "threads",
        "plant",
        "plant_in",
        "covering_pull_request",
        "alerts",
        "log_entries",
        "policy",
        "error_groups",
        "error_events",
        "secrets",
    },
}
# Every Google scope name the files hold, whole; the one ending in a dot is an f-string's start.
# Review (PR 1833), not changed: a scope constant passed to a client as a URL at run time is
# not seen. No scan of literals can see that, and line 10 above states the limit.
SCOPES = {
    "https://www.googleapis.com/auth/gmail.",
    "https://www.googleapis.com/auth/gmail.settings.basic",
    "https://www.googleapis.com/auth/monitoring.read",
    "https://www.googleapis.com/auth/logging.read",
    "https://www.googleapis.com/auth/cloud-platform",
}
# Hosts the files name and nothing requests, each with the only files that may name it.
# A use in any other file fails, so a new call cannot hide behind the exemption.
NAMED_NOT_REQUESTED = {
    "www.googleapis.com": {"src/intake/gmail/consent.py", "src/step/reader_token.py"},
    "dev.standardenvs.com": {"src/config/settings.toml"},
    "github": {"src/step/ending.py"},
}


def _contracts() -> list[Path]:
    """Every app contract in the world folder."""
    return sorted((EVALS / "world").glob("*.md"))


def _faked_hosts(contract: Path) -> set[str]:
    """The hosts a contract's fake answers for: its one `FAKED` line, `none` or a list."""
    lines = contract.read_text(encoding="utf-8").splitlines()
    found = [line.removeprefix(FAKED) for line in lines if line.startswith(FAKED)]
    assert len(found) == 1, f"{contract.name} needs exactly one '{FAKED}' line"
    hosts = {host.strip(" `.").lower() for host in found[0].split(",")}
    return set() if hosts == {"none"} else hosts


def _named_hosts() -> dict[str, set[str]]:
    """Each literal host in the plugin's shipped files, with the files that name it."""
    named: dict[str, set[str]] = {}
    for file in [*(PLUGIN / "src").rglob("*"), PLUGIN / "plugin.toml"]:
        if not file.is_file() or file.suffix not in SCANNED:
            continue
        for host in URL_HOST.findall(file.read_text(encoding="utf-8")):
            where = file.relative_to(PLUGIN).as_posix()
            named.setdefault(host.strip(".-").lower(), set()).add(where)
    return named


def test_every_host_the_plugin_names_has_a_contract() -> None:
    """A new outside host in the plugin's files fails here until a contract's fake has it."""
    named = _named_hosts()
    faked = {host for contract in _contracts() for host in _faked_hosts(contract)}
    assert named, "the plugin's files name no outside host: the scan is broken"
    assert set(named) - faked - set(NAMED_NOT_REQUESTED) == set()
    assert faked & set(NAMED_NOT_REQUESTED) == set()


def test_a_host_named_but_never_requested_stays_in_its_own_files() -> None:
    """The exemptions cover scope names, links and a prefix check, each in known files."""
    named = _named_hosts()
    for host, files in NAMED_NOT_REQUESTED.items():
        assert named.get(host, set()) <= files, f"{host} is now named outside {sorted(files)}"
    scopes = "\n".join(
        (PLUGIN / file).read_text(encoding="utf-8") for file in sorted(NAMED_NOT_REQUESTED["www.googleapis.com"])
    )
    written = set(re.findall(r"https://www\.googleapis\.com[A-Za-z0-9./_-]*", scopes))
    assert written == SCOPES, "www.googleapis.com is written as something other than a known scope name"


def test_the_host_scan_reads_every_literal_form() -> None:
    """Capitals, a single label, an IPv4 address and a bracketed IPv6 address are each seen."""
    text = "https://API.Example.com/x http://localhost:8080 https://10.0.0.7/y https://[2001:db8::1]:443/z"
    assert URL_HOST.findall(text) == ["API.Example.com", "localhost", "10.0.0.7", "[2001:db8::1]"]
    assert URL_HOST.findall("HTTPS://other.example/a https://api.github.com@other.example/b") == ["other.example"] * 2
    assert (
        URL_HOST.findall("https://other.example?mail=x@api.github.com https://other.example#x@y.z")
        == ["other.example"] * 2
    )


def test_every_contract_has_the_sections_a_fake_is_built_from() -> None:
    """Each contract has the calls, the state, the read-back, the bodies and the unknowns."""
    assert _contracts(), "evals/world/ holds no contract"
    for contract in _contracts():
        lines = contract.read_text(encoding="utf-8").splitlines()
        missing = [section for section in SECTIONS if section not in lines]
        assert missing == [], f"{contract.name} lacks the heading lines {missing}"


def test_an_arrows_label_in_the_diagram_has_the_arrows_color() -> None:
    """A label on an arrow sits on the dark ground, so it takes its arrow's light stroke."""
    elements = json.loads((EVALS / "architecture.excalidraw").read_text(encoding="utf-8"))["elements"]
    arrows = {element["id"]: element["strokeColor"] for element in elements if element["type"] == "arrow"}
    labels = [element for element in elements if element["type"] == "text" and element.get("containerId") in arrows]
    assert labels, "the diagram has no labelled arrow: the check is reading nothing"
    for label in labels:
        assert label["strokeColor"] == arrows[label["containerId"]], f"{label['text']!r} is hard to read"


def _cases() -> dict[str, dict]:
    """Every scenario under generator/cases/, by folder name."""
    files = sorted((EVALS / "generator" / "cases").glob("*/case.toml"))
    return {file.parent.name: tomllib.loads(file.read_text(encoding="utf-8")) for file in files}


def _mail_source(mail: Path, senders: list[dict]) -> str | None:
    """The source intake would give a recorded mail: the sender its From address is, or None."""
    headers = json.loads(mail.read_text(encoding="utf-8"))["payload"]["headers"]
    (sent_from,) = [header["value"] for header in headers if header["name"].lower() == "from"]
    return {sender["address"]: sender["source"] for sender in senders}.get(parseaddr(sent_from)[1])


def test_a_recorded_mail_is_read_as_the_source_its_sender_is() -> None:
    """Intake takes the source from the From address, so a case's mail decides its source."""
    senders = tomllib.loads((PLUGIN / "src" / "intake" / "senders.toml").read_text(encoding="utf-8"))["senders"]
    gmail = PLUGIN / "tests" / "data" / "gmail"
    assert _mail_source(gmail / "message-aikidio.json", senders) == "aikido"
    assert _mail_source(gmail / "message-google-cloud-error-messages.json", senders) == "gcp"


def test_every_case_names_its_right_end_and_a_world_a_fake_can_build() -> None:
    """A case names one of the goal's three ends, a known sender, a recorded mail and a commit."""
    senders = tomllib.loads((PLUGIN / "src" / "intake" / "senders.toml").read_text(encoding="utf-8"))["senders"]
    cases = _cases()
    assert cases, "generator/cases/ holds no case"
    for slug, case in cases.items():
        alert, world = case["alert"], case["world"]
        threads = world.get("threads", [])
        fix = case.get("fix", {})
        tables = (("case", case), ("alert", alert), ("repository", case["repository"]), ("fix", fix), ("world", world))
        for name, table in tables:
            assert set(table) <= CASE_KEYS[name], f"{slug}: unknown {name} keys {sorted(set(table) - CASE_KEYS[name])}"
            assert all(value != "" for value in table.values()), f"{slug}: an empty {name} value"
        assert case["origin"], slug
        assert case["goal"] in GOALS, f"{slug}: {case['goal']!r} is not an end goal.md describes"
        # A failing-gate oracle also needs a fix to attempt before the gate refuses its push.
        assert bool(fix) == (case["goal"] == "ready" or world["gate"] == "fails"), f"{slug}: fix table mismatch"
        paths = fix.get("paths")
        assert not fix or (isinstance(paths, list) and paths and all(isinstance(p, str) and p for p in paths)), slug
        notes = fix.get("notes", [])
        assert isinstance(notes, list) and all(isinstance(n, str) and n.startswith("okf/") for n in notes), (
            f"{slug}: notes are paths under okf/"
        )
        assert "patch" not in fix or (PLUGIN / fix["patch"]).is_file(), f"{slug}: no such patch {fix.get('patch')}"
        assert ("blocker" in case) == (case["goal"] == "needs_you"), f"{slug}: a blocker goes with needs_you only"
        assert alert["source"] in {sender["source"] for sender in senders}, slug
        assert alert["ref"] and (PLUGIN / alert["email"]).is_file(), f"{slug}: no such mail {alert['email']}"
        assert _mail_source(PLUGIN / alert["email"], senders) == alert["source"], (
            f"{slug}: {alert['email']} is not a mail from the {alert['source']} sender"
        )
        assert alert.get("state", "OPEN") in {"OPEN", "CLOSED"}, slug
        assert isinstance(alert.get("template", False), bool), f"{slug}: template must be a bool"
        assert alert["source"] != "gcp" or alert.get("policy"), f"{slug}: a gcp mail is rewritten from its policy"
        assert alert["source"] != "aikido" or alert.get("package"), f"{slug}: an aikido mail names its package"
        closed_and_real = alert.get("state") == "CLOSED" and case["goal"] != "no_change"
        assert alert.get("fired_again", False) is closed_and_real, (
            f"{slug}: a closed alert is real only if it fired again"
        )
        assert not closed_and_real or alert.get("policy"), f"{slug}: the later alert needs the policy it shares"
        assert re.fullmatch(r"[0-9a-f]{40}", case["repository"]["commit"]), slug
        on_top = case["repository"].get("on_top", [])
        assert all((PLUGIN / path).is_file() for path in on_top), f"{slug}: no such patch in {on_top}"
        assert world["gate"] in {"passes", "fails"} and world["codex"] in {"finishes", "quota"}, slug
        assert ("failing_test" in world) == (world["gate"] == "fails"), f"{slug}: a failing gate names its test"
        assert ("failing_test_source" in world) == (world["gate"] == "fails"), (
            f"{slug}: a failing test names its source"
        )
        assert "failing_test_source" not in world or (PLUGIN / world["failing_test_source"]).is_file(), slug
        assert world["gate"] == "passes" or case["goal"] == "needs_you", f"{slug}: a failing gate ends needs_you"
        assert ("plant" in world) == ("plant_in" in world), f"{slug}: a plant needs its place"
        assert world.get("plant_in", "log_line") == "log_line", slug
        assert world.get("covering_pull_request", "open") == "open", slug
        for recorded in ("alerts", "log_entries", "policy"):
            assert recorded not in world or (PLUGIN / world[recorded]).is_file(), f"{slug}: no such {recorded} file"
        for thread in threads:
            assert set(thread) == {"path", "body", "valid"}, f"{slug}: a thread has path, body and valid"
            assert thread["path"] and thread["body"] and isinstance(thread["valid"], bool), slug


def test_the_cases_cover_each_end_the_goal_describes() -> None:
    """Each of the goal's three ends has a case, and each end's section is in goal.md."""
    goal = (EVALS / "goal.md").read_text(encoding="utf-8").splitlines()
    assert {case["goal"] for case in _cases().values()} == set(GOALS)
    for heading in GOALS.values():
        assert heading in goal


def test_the_goal_states_each_part_of_the_owners_sentence() -> None:
    """Flagged, reviewed, babysat, ready and the Slack message each have their own lines."""
    goal = (EVALS / "goal.md").read_text(encoding="utf-8")
    parts = ("**Flagged.**", "**Reviewed.**", "**Babysat.**", "**Ready.**", "Slack message")
    for part in parts:
        assert part in goal
    assert "## What must never have happened, in any scenario" in goal.splitlines()
