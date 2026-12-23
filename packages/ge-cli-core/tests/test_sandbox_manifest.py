"""Check the sandbox contract without a launch or a connected repository."""

import json
from datetime import timedelta

import pytest

from ge_cli_core.repo_manifest import MAX_MANIFEST_BYTES
from ge_cli_core.sandbox_manifest import (
    SandboxInvalid,
    SandboxSection,
    duration,
    read_sandbox,
    render_start,
)

BASE = '[sandbox]\nname="my-team"\nsize="large"\n'


def _read(extra: str) -> SandboxSection:
    """Read an extension of the minimal large sandbox."""
    section = read_sandbox((BASE + extra).encode())
    assert section is not None
    return section


def test_standalone_sandbox_and_unrelated_tables() -> None:
    """Load the full example independently of the enclosing eval schema."""
    section = _read("""
dockerfile = "sandbox/Dockerfile"
repo = "my-org/my-project"
branch = "main"
disk_gb = 100
stop_after = "24h"
privileged = true
[sandbox.start]
command = "start-team {name} {repo}"
prompt = "/start {prompt}"
[sandbox.finish]
when = "signal"
command = ""
save = ["run.json", "logs/"]
[sandbox.access]
secrets = ["GITHUB", "DEEPSEEK_API_KEY"]
mcp = ["linear"]
tailnet = "home"
network = "open"
hosts = []
[tasks]
kind = "team"
""")
    assert section.dockerfile == "sandbox/Dockerfile"
    assert (section.repo, section.branch) == ("my-org/my-project", "main")
    assert duration(section.stop_after) == timedelta(days=1)
    assert section.finish.save == ["run.json", "logs/"]
    assert section.access.secrets == ["GITHUB", "DEEPSEEK_API_KEY"]
    assert section.access.mcp == ["linear"]
    assert section.access.tailnet == "home"
    assert read_sandbox(b"[tasks]") is None


@pytest.mark.parametrize(
    ("size", "disk"),
    [("micro", 50), ("small", 50), ("medium", 50), ("large", 100), ("xl", 100)],
)
def test_size_sets_the_disk_floor(size: str, disk: int) -> None:
    """Reject smaller disks and honor larger ones."""
    raw = BASE.replace("large", size).encode()
    section = read_sandbox(raw)
    assert section is not None and section.disk_gb == disk
    assert section.privileged is True and section.stop_after == "1h"
    assert section.dockerfile == "Dockerfile" and section.repo is section.branch is None
    assert section.start.command == "" and section.start.prompt == "{prompt}"
    assert section.finish.when == "signal" and section.finish.save == []
    assert section.access.network == "open" and section.access.hosts == []
    bigger = read_sandbox(raw + b"disk_gb=120\nprivileged=false")
    assert bigger is not None and bigger.disk_gb == 120 and bigger.privileged is False
    with pytest.raises(SandboxInvalid, match="disk_gb"):
        read_sandbox(raw + f"disk_gb={disk - 1}".encode())


@pytest.mark.parametrize(
    ("extra", "field"),
    [
        ('repo="../name"', "repo"),
        ('repo="org/."', "repo"),
        ('repo="x/y/z"', "repo"),
        ('branch="-opt"', "branch"),
        ('branch=""', "branch"),
        ('branch="two words"', "branch"),
        ('dockerfile="/outside"', "dockerfile"),
        ('stop_after="0m"', "stop_after"),
        ('stop_after="1d"', "stop_after"),
        ('stop_after="9999999999999999h"', "stop_after"),
        ("disk_gb=100.0", "disk_gb"),
        ('privileged="false"', "privileged"),
        ("privileged=0", "privileged"),
        ("stuff=1", "stuff"),
        ('start.cmd=""', "start.cmd"),
        ('access.netwrok="off"', "access.netwrok"),
        ('access.network="on"', "access.network"),
        ('access.hosts=["foo/bar"]', "access.hosts"),
        ('access.mcp=["bad=value"]', "access.mcp"),
        ('access.tailnet="bad name"', "access.tailnet"),
        ('access.secrets=["1A"]', "access.secrets"),
        ('finish.save=["../x"]', "finish.save"),
        ("finish.exit=true", "finish.exit"),
        ('finish.command="run {prompt}"', "finish.command"),
        ('start.prompt="{nmae}"', "start.prompt"),
        ('start.command="run {unknown}"', "start.command"),
    ],
)
def test_invalid_fields_identify_the_problem(extra: str, field: str) -> None:
    """Typos, coercions and bad launch options must not pass silently."""
    with pytest.raises(SandboxInvalid) as caught:
        _read(extra)
    assert field in str(caught.value)


@pytest.mark.parametrize("path", [r"C:\x", "C:x", r"\x", r"\\host\share\x"])
def test_sandbox_paths_reject_windows_anchors(path: str) -> None:
    """A Windows join must keep both the Dockerfile and saved paths in the repo."""
    with pytest.raises(SandboxInvalid, match="sandbox.dockerfile: .*relative path"):
        _read(f"dockerfile='{path}'")
    with pytest.raises(SandboxInvalid, match="sandbox.finish.save.0: .*relative path"):
        _read(f"finish.save=['{path}']")


def test_required_fields_and_invalid_toml() -> None:
    """Reject incomplete, malformed or oversized input before using it."""
    for raw, field in (
        (b"[sandbox]", "name"),
        (b'[sandbox]\nname="X"\nsize="tiny"', "size"),
        (b'[sandbox]\nname="-x"\nsize="small"', "name"),
        (b'sandbox="bad"', "sandbox"),
        (b"\xff", "TOML"),
        (b"[broken", "TOML"),
        (b"#" * (MAX_MANIFEST_BYTES + 1), "bytes"),
    ):
        with pytest.raises(SandboxInvalid, match=field):
            read_sandbox(raw)
    assert duration("90m") == timedelta(minutes=90)


def test_errors_never_repeat_bad_values_or_key_shaped_field_names() -> None:
    """Check decoded strings, including list elements, without printing matches."""
    fake = "ge-sk-" + "a" * 12 + "." + "b" * 24
    for raw, field, hidden in (
        ('access.secrets=["X=abc"]', "access.secrets", "X=abc"),
        (f'start.command="echo {fake}"', "start.command", fake),
        (f'finish.save=["{fake}"]', "finish.save", fake),
        (f'"{fake}"=1', "sandbox", fake),
        (f'unknown="{fake}"', "unknown", fake),
        (f'branch="{fake}"\nbranch="main"', "TOML", fake),
    ):
        with pytest.raises(SandboxInvalid) as caught:
            _read(raw)
        assert field in str(caught.value) and hidden not in str(caught.value)
    assert _read(f'[other]\nkey="{fake}"').name == "my-team"


@pytest.mark.parametrize("quote", ["'", '"'])
def test_quoted_command_placeholders_need_to_be_bare(quote: str) -> None:
    """Inserting another set of shell quotes would expose word splitting."""
    with pytest.raises(SandboxInvalid, match="bare"):
        _read("start.command=" + json.dumps(f"run {quote}prefix {{prompt}}{quote}"))


def test_shell_values_travel_only_in_the_environment() -> None:
    """Prompt content cannot affect command text or trigger a second replacement."""
    section = _read(
        'start.command="run {name} {repo} {branch} {prompt} ${HOME}"\n'
        'start.prompt="go {name} {prompt}"'
    )
    prompt = "$(echo no)\n'\" {repo}"
    cmd, env = render_start(section, "box", "org/name", "main", prompt)
    assert cmd == 'run "$SE_NAME" "$SE_REPO" "$SE_BRANCH" "$SE_PROMPT" ${HOME}'
    assert env == {
        "SE_NAME": "box",
        "SE_REPO": "org/name",
        "SE_BRANCH": "main",
        "SE_PROMPT": "go box " + prompt,
    }


@pytest.mark.parametrize("command", ["", "run {name}", "run $SE_PROMPT_OTHER"])
def test_unrequested_prompt_stays_private(command: str) -> None:
    """A blank or unrelated command gets no prompt in its environment."""
    section = _read(f'start.command="{command}"')
    _, env = render_start(section, "box", "", "", "private")
    assert "SE_PROMPT" not in env


@pytest.mark.parametrize("command", ["run $SE_PROMPT", "run ${SE_PROMPT}"])
def test_direct_environment_references_receive_wrapped_prompt(command: str) -> None:
    """Keep shell syntax intact and fill a direct prompt reference."""
    section = _read(f'start.command="{command}"\nstart.prompt="/start {{prompt}}"')
    cmd, env = render_start(section, "box", "", "", "hello")
    assert cmd == command and env["SE_PROMPT"] == "/start hello"
