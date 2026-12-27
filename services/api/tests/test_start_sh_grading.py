"""Which machine grades a `start.sh` launch, and what its launcher is told."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from credential_vault_support import stored_key

from ge_api.schemas import StartShLaunchRequest
from ge_api.services import start_env
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.models.credential import CredentialKind, CredentialProvider

IMAGES = {"python:3.13": "registry.example/python@sha256:" + "a" * 64}
LOGIN = stored_key(CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, secret_ref="a")
FILE_LOGIN = stored_key(
    CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, secret_ref="b"
)
KEY = {"credential": str(LOGIN.credential_id), "part": "key"}
JUDGE = {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-opus-5-5"}
MODEL = {"REWARDKIT_MODEL": {"value": "claude-opus-5-6"}}
#: The judge's names as a launcher reads them; `medium` is the default effort.
TOLD = {
    name: {"value": value}
    for name, value in (JUDGE | {"CLAUDE_CODE_MODEL_EFFORT": "medium"}).items()
}
READS = '[verifier.env]\nA = "${GRADER_FLAG:-}"\nB = "${ANTHROPIC_API_KEY}"\n'


async def _launch(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, Any],
    *,
    judge: dict[str, str] | None = None,
    login: Any = None,
    args: list[str] | None = None,
    literal_args: bool = False,
    sandbox: dict[str, Any] | None = None,
    reads: str = READS,
) -> tuple[dict[str, Any], bool, bool]:
    """The `.env` picks a launch stores, whether its launcher grades, and whether our
    grader's images stay."""
    monkeypatch.setattr(start_env, "read_credential", AsyncMock(return_value=login))
    monkeypatch.setattr(start_env, "stored_task_toml", AsyncMock(return_value=reads))
    chosen: dict[str, Any] = {"args": args or [], "env": env}
    if literal_args:
        chosen["literal_args"] = True
    start_sh, kwargs = await start_env.start_sh_grading(
        AsyncMock(),
        AsyncMock(),
        SimpleNamespace(archive_digest="sha256:a"),
        chosen,
        {"images": IMAGES} if sandbox is None else sandbox,
        judge=judge or {},
        judge_credential_id=login.credential_id if login else None,
        user_id="owner",
    )
    return start_sh["env"], bool(kwargs.get(GRADED_IN_PLACE)), "images" in kwargs


@pytest.mark.parametrize(
    "payload",
    [{}, {"args": []}, {"args": [], "literal_args": False}],
    ids=["omitted", "old-empty-client", "false-and-empty"],
)
async def test_our_grader_gets_the_login_and_the_launcher_only_the_judges_names(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]
) -> None:
    """Omitted, old `[]` and `literal_args=False` keep two-phase grading."""
    agent = {"TEAM_SEAT_A_KEY": KEY}
    dumped = StartShLaunchRequest.model_validate(payload | {"env": agent}).model_dump()
    monkeypatch.setattr(start_env, "read_credential", AsyncMock(return_value=LOGIN))
    monkeypatch.setattr(start_env, "stored_task_toml", AsyncMock(return_value=READS))
    stored, kwargs = await start_env.start_sh_grading(
        AsyncMock(),
        AsyncMock(),
        SimpleNamespace(archive_digest="sha256:a"),
        dumped,
        {"images": IMAGES},
        judge=JUDGE,
        judge_credential_id=LOGIN.credential_id,
        user_id="owner",
    )
    assert (bool(kwargs.get(GRADED_IN_PLACE)), "images" in kwargs) == (False, True)
    assert stored["env"] == agent | TOLD


@pytest.mark.parametrize("why", ["args", "empty_args", "sandbox"])
async def test_a_launcher_that_grades_is_given_the_judges_login_too(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Literal arguments (including `[]`) and in-place tasks leave grading to it."""
    how: dict[str, Any] = (
        {"args": ["--preflight"]}
        if why == "args"
        else {"args": [], "literal_args": True}
        if why == "empty_args"
        else {"sandbox": {GRADED_IN_PLACE: 1}}
    )
    env, in_place, images = await _launch(
        monkeypatch, {}, judge=JUDGE, login=LOGIN, **how
    )
    assert (in_place, images) == (True, False)
    assert env == TOLD | {"JUDGE_ENV_ANTHROPIC_API_KEY": KEY}


async def test_a_login_that_is_a_file_is_never_written_as_a_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A script takes names alone; the launch still goes."""
    env, in_place, _ = await _launch(
        monkeypatch,
        {},
        judge={"REWARDKIT_JUDGE": "codex"},
        login=FILE_LOGIN,
        args=["x"],
    )
    assert in_place
    assert not [name for name, entry in env.items() if "credential" in entry]


@pytest.mark.parametrize(
    ("env", "judge", "login", "in_place"),
    [
        # Today's page: the judge and its login come as names alone.
        ({"REWARDKIT_JUDGE": {"value": "codex"}}, None, None, True),
        ({"JUDGE_ENV_ANTHROPIC_API_KEY": KEY}, None, None, True),
        # A judge picked in the ordinary fields, whose login is still only a name.
        ({"JUDGE_ENV_ANTHROPIC_API_KEY": KEY}, JUDGE, None, True),
        ({"JUDGE_ENV_ANTHROPIC_API_KEY": KEY}, JUDGE, LOGIN, False),
        ({"JUDGE_ENV_OPENAI_API_KEY": KEY}, JUDGE, LOGIN, True),
        # A judge picked with no model, and one whose own model our grader gets.
        (MODEL, {"REWARDKIT_JUDGE": "claude-code"}, LOGIN, True),
        (MODEL, JUDGE, LOGIN, False),
        # Names `[verifier.env]` reads, one with a default; the login fills the second.
        ({"GRADER_FLAG": {"value": "x"}}, JUDGE, LOGIN, True),
        ({"ANTHROPIC_API_KEY": KEY}, JUDGE, LOGIN, False),
        ({"ANTHROPIC_API_KEY": KEY}, None, None, True),
        # What only the agents read, or nothing at all.
        ({"OTHER": {"value": "x"}}, None, None, False),
        ({}, None, None, False),
    ],
)
async def test_a_value_only_the_script_was_given_keeps_the_grading_there(
    monkeypatch: pytest.MonkeyPatch, env, judge, login, in_place
) -> None:
    """Our grader never sees the launcher's `.env`, so it would grade without it."""
    _, stays, _ = await _launch(monkeypatch, env, judge=judge, login=login)
    assert stays is in_place


@pytest.mark.parametrize(
    ("name", "judge", "in_place"),
    [
        # Nobody named a judge or a value, so only the script can have one of its own.
        ("REWARDKIT_JUDGE", None, True),
        ("GRADER_FLAG", JUDGE, True),
        # The picked judge, a judge's name left empty, and the owner's saved token.
        ("REWARDKIT_JUDGE", JUDGE, False),
        ("OPENAI_API_KEY", None, False),
        ("HF_TOKEN", None, False),
    ],
)
async def test_a_name_the_verifier_requires_and_nobody_gave_keeps_the_grading_there(
    monkeypatch: pytest.MonkeyPatch, name: str, judge, in_place: bool
) -> None:
    """Our grader would stop on it, after the agents were paid for."""
    reads = f'[verifier.env]\nA = "${{{name}}}"\n'
    _, stays, _ = await _launch(monkeypatch, {}, judge=judge, reads=reads)
    assert stays is in_place


def test_the_names_a_verifier_reads_leave_out_the_agents_own() -> None:
    """A name with a default is read too; `[environment.env]` is not the grader's."""
    toml = READS + '[environment.env]\nC = "${AGENTS_ONLY}"\n'
    assert start_env.verifier_vars(toml) == {"GRADER_FLAG", "ANTHROPIC_API_KEY"}
    assert start_env.verifier_vars("not toml [") == set()


async def test_required_rewardkit_judge_no_pick_then_pick_then_clear_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server parity for no pick -> pick (including file login) -> clear when
    `[verifier.env]` requires `REWARDKIT_JUDGE`."""
    reads = '[verifier.env]\nA = "${REWARDKIT_JUDGE}"\n'
    # 1. No pick: script grades with its own default judge; no login written.
    no_pick_env, no_pick_in_place, no_pick_images = await _launch(
        monkeypatch, {}, judge=None, login=None, reads=reads
    )
    assert (no_pick_in_place, no_pick_images, no_pick_env) == (True, False, {})

    # 2. Pick (with file sign-in): site grades; file sign-in stays out of `.env`.
    pick_env, pick_in_place, pick_images = await _launch(
        monkeypatch, {}, judge=JUDGE, login=FILE_LOGIN, reads=reads
    )
    assert (pick_in_place, pick_images, pick_env) == (False, True, TOLD)

    # 3. Clear back to no pick: returns to script fallback with zero hidden login.
    clear_env, clear_in_place, clear_images = await _launch(
        monkeypatch, {}, judge=None, login=None, reads=reads
    )
    assert (clear_in_place, clear_images, clear_env) == (True, False, {})
