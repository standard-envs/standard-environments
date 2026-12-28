"""The names a package's `.env.example` declares and the `.env` a start.sh run gets."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from ge_cli_core.scrubber import Scrubber
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    sign_in_is_file,
)
from ge_core.models.start_env import (
    DeclaredName,
    StartEnv,
    declared_names,
    judge_address_host,
    login_texts,
    start_env_text,
    with_verifier_host,
)

EXAMPLE = """\
# Copy to .env. Set A_NAME=value on each line you need.
MODEL_PROXY=
export MODEL_PROXY_KEY=
JUDGE = claude-code

# Optional:
# JUDGE_MODEL=
#SEAT_LEAD_URL=https://example.test
# MODEL_PROXY=a second mention
"""


def test_the_example_names_live_lines_first_then_commented_ones() -> None:
    """A commented line is optional, prose names nothing, and a live line wins over a
    comment that names it again."""
    assert declared_names(EXAMPLE) == (
        DeclaredName("MODEL_PROXY", optional=False),
        DeclaredName("MODEL_PROXY_KEY", optional=False),
        DeclaredName("JUDGE", optional=False),
        DeclaredName("JUDGE_MODEL", optional=True),
        DeclaredName("SEAT_LEAD_URL", optional=True),
    )


def _read_back(text: str) -> dict[str, str]:
    """Parse as a launcher does: split on the first `=`, strip, drop one quote pair."""
    found = {}
    for line in text.splitlines():
        name, value = line.split("=", 1)
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        found[name] = value
    return found


def test_the_env_holds_plain_values_and_only_the_logins_the_run_named() -> None:
    """Each value reads back as given, an unnamed task secret stays out, and a login
    with no value on the machine is left out."""
    login = {"credential": str(uuid4()), "part": "key"}
    env = {
        "JUDGE": {"value": "claude-code"},
        "QUOTED": {"value": '"kept quotes"'},
        "SPACED": {"value": " ends in a space "},
        "KEY": login,
        "GONE": login,
    }

    text = start_env_text(env, {"KEY": "sk=a#b", "HF_TOKEN": "hf"})

    assert _read_back(text) == {
        "JUDGE": "claude-code",
        "QUOTED": '"kept quotes"',
        "SPACED": " ends in a space ",
        "KEY": "sk=a#b",
    }


@pytest.mark.parametrize(
    "value",
    [
        "claude code",
        "a # b",
        "https://proxy.test/v1?a=1&b=2",
        "pa$$word",
        "back\\slash",
        'say "hi"',
        "it's",
    ],
)
def test_a_launcher_that_sources_the_env_reads_the_same_value(
    tmp_path: Path, value: str
) -> None:
    """A `start.sh` can source its `.env` or parse it, and both read what was typed."""
    text = start_env_text({"NAME": {"value": value}}, {})
    (tmp_path / ".env").write_text(text, encoding="utf-8")

    sourced = subprocess.run(
        ["/bin/sh", "-c", '. ./.env && printf %s "$NAME"'],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert sourced.stdout == value
    assert _read_back(text) == {"NAME": value}


@pytest.mark.parametrize(
    "value",
    [
        "it's a \\",
        'it\'s "quoted"',
        "it's $HOME",
        "it's `touch ran`",
        "it's $(touch ran)",
        'it\'s \\" \\$HOME \\\\ "$(touch ran)" `touch ran` \\',
    ],
    ids=["backslash", "quote", "dollar", "backtick", "command", "together"],
)
def test_a_sourced_value_with_an_apostrophe_stays_text(
    tmp_path: Path, value: str
) -> None:
    """Double quotes hold the apostrophe, and nothing inside them is expanded or run."""
    (tmp_path / ".env").write_text(
        start_env_text({"NAME": {"value": value}}, {}), encoding="utf-8"
    )

    sourced = subprocess.run(
        ["/bin/sh", "-c", '. ./.env && printf %s "$NAME"'],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert sourced.stdout == value
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize(
    ("login", "added"),
    [
        ("made-up's-$old-`key`", [r"made-up's-\$old-\`key\`"]),
        ("made-up-old-key\n", ["made-up-old-key"]),
        # The line holds these as they are, the last with its end doubled.
        ("made-up-$old-`key`", []),
        ("made-up's", []),
        ("made-up's-key\\", []),
    ],
)
def test_a_masker_knows_each_text_a_login_can_show(
    login: str, added: list[str]
) -> None:
    """A printed `.env` line and the login itself are both masked, whichever text is
    named first, with none of the longer one's end left over."""
    line = start_env_text({"KEY": {"credential": "id"}}, {"KEY": login.strip()})

    assert login_texts(login) == added
    for known in ([login, *added], [*added, login]):
        masked = Scrubber(known)(f"{line.strip()} read {login.strip()}.")
        assert masked.replace('"', "").replace("'", "") == (
            "KEY=[redacted:credential] read [redacted:credential]."
        )


def test_a_run_that_names_nothing_gets_no_env() -> None:
    """A run with arguments alone, or no picks, has no line to write."""
    assert start_env_text(None, {"HF_TOKEN": "hf"}) == ""
    assert start_env_text({}, {"HF_TOKEN": "hf"}) == ""


@pytest.mark.parametrize(
    "env",
    [
        {"NAME": {"value": "two\nlines"}},
        {"NAME": {"value": "a\0b"}},
        {"BAD NAME": {"value": "x"}},
        {"NAME": {"value": "x", "credential": str(uuid4())}},
        {"NAME": {"credential": str(uuid4()), "part": "secret"}},
    ],
    ids=["line-break", "nul", "name", "both-sources", "part"],
)
def test_an_entry_a_env_line_cannot_hold_is_refused(env: object) -> None:
    """A line break, a NUL, a name no shell reads, two sources and an unknown part."""
    with pytest.raises(ValidationError):
        TypeAdapter(StartEnv).validate_python(env)


@pytest.mark.parametrize(
    ("provider", "kind", "is_file"),
    [
        (CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, True),
        (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION, True),
        (CredentialProvider.ANTHROPIC, CredentialKind.OAUTH_SUBSCRIPTION, False),
        (CredentialProvider.OPENAI, CredentialKind.API_KEY, False),
    ],
)
def test_only_a_cli_that_reads_a_login_file_signs_in_with_one(
    provider: CredentialProvider, kind: CredentialKind, is_file: bool
) -> None:
    """Claude's sign-in is a one-line token; Codex's and Grok's are files."""
    assert sign_in_is_file(provider, kind) is is_file


@pytest.mark.parametrize(
    "held",
    [
        '[verifier.environment]\nnetwork_mode = "no-network"\n',
        '[verifier.environment]\nnetwork_mode = "public"\n',
        '[environment]\nnetwork_mode = "allowlist"\nallowed_hosts = ["pypi.org"]\n',
        '[verifier]\nnetwork_mode = "allowlist"\nallowed_hosts = ["box.example.com"]\n',
    ],
    ids=["offline", "open", "the agents'", "already there"],
)
def test_a_judges_host_changes_only_a_verifiers_own_allowlist(held: str) -> None:
    """Nothing opens a closed verifier, or the network the agents share."""
    assert with_verifier_host(held.encode(), "box.example.com") == held.encode()


def test_a_judges_host_joins_each_allowlist_the_verifier_has() -> None:
    """Harbor reads the phase's list and its environment's, so both take the host."""
    held = """
[verifier]
network_mode = "allowlist"
[verifier.environment]
network_mode = "allowlist"
allowed_hosts = ["a.example"]
"""
    opened = tomllib.loads(with_verifier_host(held.encode(), "b.example").decode())
    assert opened["verifier"]["allowed_hosts"] == ["b.example"]
    hosts = opened["verifier"]["environment"]["allowed_hosts"]
    assert hosts == ["a.example", "b.example"]


def test_a_judges_host_joins_a_graded_steps_own_allowlist() -> None:
    """A step's verifier environment replaces the task's, so it takes the host too."""
    held = """
[[steps]]
name = "build"
[steps.verifier.environment]
network_mode = "allowlist"
allowed_hosts = ["a.example"]

[[steps]]
name = "offline"
[steps.verifier.environment]
network_mode = "no-network"
"""
    opened = tomllib.loads(with_verifier_host(held.encode(), "b.example").decode())
    build, offline = (step["verifier"]["environment"] for step in opened["steps"])
    assert build["allowed_hosts"] == ["a.example", "b.example"]
    assert offline == {"network_mode": "no-network"}


def test_a_host_harbor_refuses_leaves_the_task_as_it_was() -> None:
    """An allowlist entry Harbor cannot read would fail the whole run."""
    held = b'[verifier]\nnetwork_mode = "allowlist"\nallowed_hosts = ["a.example"]\n'
    assert with_verifier_host(held, "my_box.example.com") == held


@pytest.mark.parametrize(
    ("env", "host"),
    [
        ({"JUDGE_ENV_URL": {"part": "address"}}, "box.example.com"),
        ({"JUDGE_ENV_KEY": {"part": "key"}}, None),
        ({"JUDGE_ENV_LOST": {"part": "address"}}, None),
        ({"JUDGE_ENV_URL": {"value": "https://typed.example"}}, None),
        ({"LANE_PROXY": {"part": "address"}}, None),
    ],
    ids=["address", "key", "no secret", "plain text", "the team's"],
)
def test_only_a_judges_saved_address_names_a_host(
    env: dict[str, dict[str, str]], host: str | None
) -> None:
    """The team's own proxy and a value typed as text open nothing."""
    secrets = dict.fromkeys(
        ("JUDGE_ENV_URL", "JUDGE_ENV_KEY", "LANE_PROXY"), "https://box.example.com/v1"
    )
    assert judge_address_host(env, secrets) == host
