"""The operator CLI's credential surface (ticket 015, against 101's vault).

Both queueing verbs -- `gate` and `job-submit` -- can fail for credential
reasons before anything is enqueued, and the person who typed the command is
still there to be told. These tests pin the two things that were wrong the
first time 015 ran the ladder through the vault: `gate` had no way to name a
credential, and a selection failure reached the operator as a traceback.

Parser-level rather than end-to-end on purpose. What broke was the interface --
a missing flag and an uncaught exception class -- and neither needs a database,
a worker, or a container to assert.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import ge_api.cli as api_cli
from ge_api.cli import (
    CREDENTIAL_ERRORS,
    _enforce_gate_batch_cap,
    _parse_env,
    _validate_gate_batch,
    build_parser,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_HELP


@pytest.mark.parametrize("command", ["gate", "job-submit"])
def test_both_queueing_verbs_can_name_a_credential(command: str) -> None:
    """Auto-selection is ambiguous for anyone holding two subscriptions.

    R24 puts OAuth first and R27 has users supplying more than one, so an
    Anthropic credential for the agent plus a Codex one for the judge is the
    ordinary setup -- and `select_credential_for_agents` refuses to guess
    between them. Without a flag on both verbs, that user cannot queue
    anything.
    """
    args = build_parser().parse_args([command, "task-id", "--credential-id", "cred-id"])

    assert args.credential_id == "cred-id"


def test_job_submit_accepts_exact_ordered_openrouter_targets() -> None:
    args = build_parser().parse_args(
        [
            "job-submit",
            "task-id",
            "--target",
            "aider=openai/gpt-4.1",
            "--target",
            "goose=anthropic/claude-sonnet-4",
        ]
    )

    assert args.targets == [
        "aider=openai/gpt-4.1",
        "goose=anthropic/claude-sonnet-4",
    ]
    assert args.agents is None
    assert args.models is None


@pytest.mark.parametrize("command", ["gate", "job-submit"])
def test_naming_no_credential_is_still_allowed(command: str) -> None:
    """Omitting it must stay the platform-metered path, not an error."""
    args = build_parser().parse_args([command, "task-id"])

    assert args.credential_id is None


def test_every_credential_failure_a_submission_can_hit_is_caught() -> None:
    """The tuple both verbs catch, checked against the classes that exist.

    Written as a set comparison rather than four `in` assertions so that a new
    failure class added to `services.credentials` fails here -- which is the
    only place that would notice before an operator saw a stack trace.
    """
    assert set(CREDENTIAL_ERRORS) == {
        CredentialSelectionAmbiguous,
        # Added by 101 after a review found four provider/kind pairs that
        # cannot share an environment at all -- an Anthropic OAuth agent needs
        # ANTHROPIC_API_KEY absent and an Anthropic API-key judge needs it
        # present. This test is what caught the omission.
        CredentialRolesConflict,
        CredentialNotFound,
        CredentialForbidden,
        CredentialUnusable,
    }
    assert all(issubclass(error, Exception) for error in CREDENTIAL_ERRORS)


STORED_ARCHIVE = "sha256:" + "b" * 64  # ingest always writes a version's archive


@pytest.fixture(autouse=True)
def _stored_bundle_reads_nothing(monkeypatch) -> None:
    """Stub the stored-bundle reads: these tests check what the submit receives."""
    monkeypatch.setattr(api_cli, "read_task_continuation", AsyncMock(return_value=None))
    monkeypatch.setattr(
        api_cli, "resolve_sandbox", AsyncMock(return_value=("docker", {}))
    )


async def test_job_submit_uses_the_configured_estimate_inputs(
    monkeypatch, capsys
) -> None:
    task_id = uuid4()
    captured: dict[str, object] = {}

    class Session:
        async def execute(self, statement):
            """The submitted task has no generated-origin mark or receipt."""
            return []

        async def scalars(self, statement):
            """The submitted task has no author-trust grant."""
            return []

        async def get(self, model, identity):
            assert identity == task_id
            return SimpleNamespace(
                task_id=task_id,
                qualified_name="acme/widget",
                version="1",
                digest="sha256:" + "a" * 64,
                archive_digest=STORED_ARCHIVE,
            )

        async def rollback(self):  # pragma: no cover - refusal-only path
            raise AssertionError("unexpected rollback")

    @asynccontextmanager
    async def fake_scope():
        yield Session()

    async def fake_submit(session, task, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(job_id=uuid4(), estimated_usd=2.5, env=[])

    api_settings = api_cli.get_api_settings().model_copy(
        update={
            "job_estimated_tokens_per_trial": 234_567,
            "job_blended_usd_per_million_tokens": 21.5,
        }
    )
    monkeypatch.setattr(api_cli, "get_api_settings", lambda: api_settings)
    monkeypatch.setattr(api_cli, "session_scope", fake_scope)
    monkeypatch.setattr(
        api_cli,
        "_ensure_user",
        lambda session, user: _async_value(SimpleNamespace(user_id=user)),
    )
    monkeypatch.setattr(api_cli, "submit_task_job", fake_submit)

    args = build_parser().parse_args(["job-submit", str(task_id)])
    assert await api_cli._run_job_submit(args) == 0
    capsys.readouterr()

    assert captured["estimated_tokens_per_trial"] == 234_567
    assert captured["blended_usd_per_million_tokens"] == 21.5
    assert captured["model_catalogs"] == api_settings.credential_model_catalogs
    assert captured["may_spend_owner_keys"] is False


async def test_job_submit_freezes_harness_versions_like_the_api(
    monkeypatch, capsys
) -> None:
    """Codex, PR 490: a CLI launch must not drift with the installer's newest."""
    task_id = uuid4()
    captured: dict[str, object] = {}
    frozen_calls: list[dict[str, object]] = []

    class Session:
        async def execute(self, statement):
            """The submitted task has no generated-origin mark or receipt."""
            return []

        async def scalars(self, statement):
            """The submitted task has no author-trust grant."""
            return []

        async def get(self, model, identity):
            return SimpleNamespace(
                task_id=task_id,
                qualified_name="acme/widget",
                version="1",
                digest="sha256:" + "a" * 64,
                archive_digest=STORED_ARCHIVE,
            )

    @asynccontextmanager
    async def fake_scope():
        yield Session()

    async def fake_submit(session, task, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(job_id=uuid4(), estimated_usd=2.5, env=[])

    async def fake_freeze(session, **kwargs):
        frozen_calls.append(kwargs)
        return {"codex": "0.156.1"}

    monkeypatch.setattr(api_cli, "session_scope", fake_scope)
    monkeypatch.setattr(
        api_cli,
        "_ensure_user",
        lambda session, user: _async_value(SimpleNamespace(user_id=user)),
    )
    monkeypatch.setattr(api_cli, "submit_task_job", fake_submit)
    monkeypatch.setattr(api_cli, "freeze_launch_versions", fake_freeze)

    args = build_parser().parse_args(["job-submit", str(task_id), "--agent", "codex"])
    assert await api_cli._run_job_submit(args) == 0
    capsys.readouterr()

    assert frozen_calls == [
        {
            "targets": [],
            "agents": ["codex"],
            "requested": {},
            "enabled": api_cli.get_settings().harness_versions_enabled,
            "refusal": api_cli.JobSubmissionRefused,
        }
    ]
    assert captured["harness_versions"] == {"codex": "0.156.1"}


@pytest.mark.parametrize(
    ("flags", "options"),
    [([], None), (["--reasoning-effort", "high"], {"reasoning_effort": "high"})],
)
async def test_job_submit_passes_on_the_level_it_is_given(
    monkeypatch, capsys, flags, options
) -> None:
    """A launch must name a level, so the command has to be able to name one."""
    task_id = uuid4()
    captured: dict[str, object] = {}

    class Session:
        """The one session the command opens."""

        async def execute(self, statement):
            """The submitted task has no generated-origin mark or receipt."""
            return []

        async def scalars(self, statement):
            """The submitted task has no author-trust grant."""
            return []

        async def get(self, model, identity):
            """The submitted task."""
            return SimpleNamespace(
                task_id=task_id,
                qualified_name="acme/widget",
                version="1",
                digest="sha256:" + "a" * 64,
                archive_digest=STORED_ARCHIVE,
            )

    @asynccontextmanager
    async def fake_scope():
        """Yield the fake session."""
        yield Session()

    async def fake_submit(session, task, **kwargs):
        """Record what the command launches."""
        captured.update(kwargs)
        return SimpleNamespace(job_id=uuid4(), estimated_usd=2.5, env=[])

    async def fake_freeze(session, **kwargs):
        """Freeze nothing."""
        return {}

    monkeypatch.setattr(api_cli, "session_scope", fake_scope)
    monkeypatch.setattr(
        api_cli,
        "_ensure_user",
        lambda session, user: _async_value(SimpleNamespace(user_id=user)),
    )
    monkeypatch.setattr(api_cli, "submit_task_job", fake_submit)
    monkeypatch.setattr(api_cli, "freeze_launch_versions", fake_freeze)

    args = build_parser().parse_args(
        ["job-submit", str(task_id), "--agent", "claude-code", *flags]
    )
    assert await api_cli._run_job_submit(args) == 0
    capsys.readouterr()

    assert captured["agent_options"] == options


async def _async_value(value):
    return value


@pytest.mark.parametrize("command", ["gate", "job-submit"])
def test_selector_help_uses_the_shared_exact_contract(command: str, capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args([command, "--help"])

    assert excinfo.value.code == 0
    rendered = " ".join(capsys.readouterr().out.split())
    assert " ".join(JOB_ENV_SELECTOR_HELP.split()) in rendered
    assert "openrouter/<vendor>/<model> for a provider LLM judge" in rendered
    assert "REWARDKIT_MODEL must name a value reviewed for that CLI judge" in rendered


def test_malformed_selector_error_does_not_echo_the_supplied_text() -> None:
    opaque = "opaque-secret-without-an-equals-sign"

    with pytest.raises(ValueError) as excinfo:
        _parse_env([opaque])

    assert str(excinfo.value) == "--env expects NAME=VALUE"
    assert opaque not in str(excinfo.value)


def test_gate_all_requires_a_positive_bounded_limit_and_scope_flags() -> None:
    args = build_parser().parse_args(
        ["gate", "--all", "--limit", "480", "--org", "apex-agents", "--original-only"]
    )
    _validate_gate_batch(args)
    assert args.limit == 480
    assert args.org == "apex-agents"
    assert args.original_only is True
    assert args.include_oracle is False

    for argv in (["gate", "--all"], ["gate", "--all", "--limit", "0"]):
        with pytest.raises(ValueError, match="positive --limit"):
            _validate_gate_batch(build_parser().parse_args(argv))


def test_paid_batch_requires_positive_estimate_and_finite_cap() -> None:
    args = build_parser().parse_args(
        [
            "gate",
            "--all",
            "--limit",
            "4",
            "--include-oracle",
            "--estimated-usd",
            "0.25",
            "--max-oracle-usd",
            "1.00",
        ]
    )
    _validate_gate_batch(args)
    assert args.max_oracle_usd == 1.0

    with pytest.raises(ValueError, match="--max-oracle-usd"):
        _validate_gate_batch(
            build_parser().parse_args(
                ["gate", "--all", "--limit", "4", "--include-oracle"]
            )
        )

    with pytest.raises(ValueError, match="requires --include-oracle"):
        _validate_gate_batch(
            build_parser().parse_args(
                ["gate", "--all", "--limit", "4", "--max-oracle-usd", "1.00"]
            )
        )


def test_gate_batch_cap_refuses_all_before_enqueue_and_names_safe_limit() -> None:
    args = build_parser().parse_args(
        [
            "gate",
            "--all",
            "--limit",
            "5",
            "--include-oracle",
            "--estimated-usd",
            "0.25",
            "--max-oracle-usd",
            "1.00",
        ]
    )
    with pytest.raises(ValueError, match=r"use --limit 4"):
        _enforce_gate_batch_cap(5, args)
    _enforce_gate_batch_cap(4, args)


def test_single_gate_paid_authorization_requires_a_valid_cap() -> None:
    nop_only = build_parser().parse_args(["gate", "task-id"])
    assert api_cli._validate_gate_single(nop_only) == (False, 0.0)

    paid = build_parser().parse_args(
        [
            "gate",
            "task-id",
            "--include-oracle",
            "--estimated-usd",
            "0.25",
            "--max-oracle-usd",
            "0.25",
        ]
    )
    assert api_cli._validate_gate_single(paid) == (True, 0.25)

    invalid_argv = (
        ["gate", "task-id", "--max-oracle-usd", "1.00"],
        ["gate", "task-id", "--include-oracle"],
        [
            "gate",
            "task-id",
            "--include-oracle",
            "--estimated-usd",
            "0",
            "--max-oracle-usd",
            "1.00",
        ],
        [
            "gate",
            "task-id",
            "--include-oracle",
            "--estimated-usd",
            "0.25",
            "--max-oracle-usd",
            "0.24",
        ],
    )
    for argv in invalid_argv:
        with pytest.raises(ValueError):
            api_cli._validate_gate_single(build_parser().parse_args(argv))


async def test_a_cli_built_vault_writes_under_tmp_not_the_checkout() -> None:
    """The CLI's `build_secret_store(get_settings())` once filled `cwd/.ge-data`."""
    from pathlib import Path

    from ge_core.adapters.factory import build_secret_store
    from ge_core.config import Settings

    settings = Settings()
    ref = await build_secret_store(settings).put("sk-test-hermetic-data-dir-0123456789")
    written = settings.secrets_root / ref.split(":", 1)[1]

    assert written.is_file()
    assert (Path.cwd() / ".ge-data").resolve() not in written.resolve().parents


async def test_job_submit_freezes_the_named_skill_overlay(monkeypatch) -> None:
    """Skill overlays (2026-10-08): the operator launch takes an overlay as `/jobs`
    does, loaded as the submitting user so another's stays not found."""
    task_id = uuid4()
    overlay_id = uuid4()
    captured: dict = {}
    loaded: list = []

    class Session:
        """The one task `job-submit` reads, and nothing else."""

        async def execute(self, statement):
            """The submitted task has no generated-origin mark or receipt."""
            return []

        async def scalars(self, statement):
            """The submitted task has no author-trust grant."""
            return []

        async def get(self, _model, _id):
            """The task row `job-submit` names."""
            return SimpleNamespace(
                task_id=task_id,
                qualified_name="acme/widget",
                version="1",
                digest="sha256:" + "a" * 64,
                archive_digest=STORED_ARCHIVE,
            )

    @asynccontextmanager
    async def fake_scope():
        """A session scope over the stub session."""
        yield Session()

    async def fake_submit(session, task, **kwargs):
        """Record what the launch was asked to freeze."""
        captured.update(kwargs)
        return SimpleNamespace(job_id=uuid4(), estimated_usd=0.0, env=[])

    async def fake_load(session, principal, wanted):
        """The caller's overlay, recording who asked for which."""
        loaded.append((principal.user_id, wanted))
        return SimpleNamespace(
            overlay_id=wanted,
            manifest_digest="sha256:" + "d" * 64,
            folders=["review-security"],
            label=None,
            owner_only=False,
        )

    monkeypatch.setattr(api_cli, "session_scope", fake_scope)
    monkeypatch.setattr(
        api_cli,
        "_ensure_user",
        lambda session, user: _async_value(SimpleNamespace(user_id=user)),
    )
    monkeypatch.setattr(api_cli, "submit_task_job", fake_submit)
    monkeypatch.setattr("ge_api.services.skill_overlays.load_skill_overlay", fake_load)

    args = build_parser().parse_args(
        ["job-submit", str(task_id), "--skill-overlay", str(overlay_id)]
    )
    assert await api_cli._run_job_submit(args) == 0

    assert loaded == [(api_cli.DEFAULT_OWNER, overlay_id)]
    assert captured["skill_overlay"] == {
        "overlay_id": str(overlay_id),
        "manifest_digest": "sha256:" + "d" * 64,
        "folders": ["review-security"],
        "label": None,
    }
