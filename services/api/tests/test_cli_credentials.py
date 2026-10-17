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
from uuid import uuid4

import pytest
import sqlalchemy as sa

import ge_api.cli as api_cli
from ge_api.cli import (
    CREDENTIAL_ERRORS,
    _enforce_gate_batch_cap,
    _parse_env,
    _run_gate,
    _run_gate_all,
    _validate_gate_batch,
    build_parser,
)
from ge_api.db.session import dispose_engine
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.job_env import JOB_ENV_SELECTOR_HELP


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


async def test_job_submit_uses_the_configured_estimate_inputs(
    monkeypatch, capsys
) -> None:
    task_id = uuid4()
    captured: dict[str, object] = {}

    class Session:
        async def scalars(self, statement):
            """The submitted task has no generated-origin row."""
            return []

        async def get(self, model, identity):
            assert identity == task_id
            return SimpleNamespace(
                task_id=task_id,
                qualified_name="acme/widget",
                version="1",
                digest="sha256:" + "a" * 64,
                archive_digest=None,  # no stored bundle: nothing to freeze (PR 345)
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


async def test_job_submit_freezes_harness_versions_like_the_api(
    monkeypatch, capsys
) -> None:
    """Codex, PR 490: a CLI launch must not drift with the installer's newest."""
    task_id = uuid4()
    captured: dict[str, object] = {}
    frozen_calls: list[dict[str, object]] = []

    class Session:
        async def scalars(self, statement):
            """The submitted task has no generated-origin row."""
            return []

        async def get(self, model, identity):
            return SimpleNamespace(
                task_id=task_id,
                qualified_name="acme/widget",
                version="1",
                digest="sha256:" + "a" * 64,
                archive_digest=None,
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


async def test_nop_batch_scope_and_selector_propagation(
    engine, database_url, monkeypatch, capsys
) -> None:
    user_id = f"batch-user-{uuid4()}"
    org = f"batch-org-{uuid4()}"
    original, fork, other = uuid4(), uuid4(), uuid4()
    digests = {
        original: "sha256:" + "1" * 64,
        fork: "sha256:" + "2" * 64,
        other: "sha256:" + "3" * 64,
    }
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role) VALUES (:user, 'contributor'::role)"
            ),
            {"user": user_id},
        )
        for task_id, task_org, name, parent in (
            (original, org, "original", None),
            (fork, org, "fork", digests[original]),
            (other, "another-org", "other", None),
        ):
            await connection.execute(
                sa.text(
                    "INSERT INTO tasks (task_id, org, name, version, digest, "
                    "archive_digest, state, contributor_id, title, domain, "
                    "forked_from_digest) VALUES (:task, :org, :name, 1, :digest, "
                    ":digest, 'draft'::review_state, :user, :name, 'test', :parent)"
                ),
                {
                    "task": task_id,
                    "org": task_org,
                    "name": name,
                    "digest": digests[task_id],
                    "user": user_id,
                    "parent": parent,
                },
            )

    monkeypatch.setenv("GE_API_DATABASE_URL", database_url)
    await dispose_engine()
    args = build_parser().parse_args(
        [
            "gate",
            "--all",
            "--limit",
            "10",
            "--org",
            org,
            "--original-only",
            "--as-user",
            user_id,
            "--env",
            "REWARDKIT_JUDGE=codex",
        ]
    )
    try:
        assert await _run_gate_all(args) == 0
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    sa.text(
                        "SELECT r.task_id, r.oracle_authorized, j.estimated_usd, "
                        "e.name, e.value FROM validity_gate_runs r "
                        "JOIN job_submissions j ON j.job_id = r.job_id "
                        "JOIN job_env e ON e.job_id = j.job_id "
                        "WHERE j.submitted_by = :user"
                    ),
                    {"user": user_id},
                )
            ).one()
        assert row == (
            original,
            False,
            0.0,
            "REWARDKIT_JUDGE",
            "codex",
        )
        assert await _run_gate_all(args) == 0
        async with engine.connect() as connection:
            assert (
                await connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM job_submissions "
                        "WHERE submitted_by = :user"
                    ),
                    {"user": user_id},
                )
                == 1
            )
        assert "active  1 ladders skipped or reused" in capsys.readouterr().out

        async with engine.begin() as connection:
            await connection.execute(
                sa.text(
                    "UPDATE job_submissions SET status = 'succeeded'::run_status, "
                    "finished_at = now() WHERE submitted_by = :user"
                ),
                {"user": user_id},
            )
            await connection.execute(
                sa.text(
                    "INSERT INTO validity_gate_results "
                    "(task_id, digest, nop_reward, nop_exceptions) "
                    "VALUES (:task, :digest, 0.0, 0)"
                ),
                {"task": original, "digest": digests[original]},
            )

        # Nop-only replay leaves the completed free rung untouched.
        assert await _run_gate_all(args) == 0
        paid_args = build_parser().parse_args(
            [
                "gate",
                "--all",
                "--limit",
                "10",
                "--org",
                org,
                "--original-only",
                "--as-user",
                user_id,
                "--env",
                "REWARDKIT_JUDGE=codex",
                "--include-oracle",
                "--estimated-usd",
                "0.25",
                "--max-oracle-usd",
                "1.00",
            ]
        )
        assert await _run_gate_all(paid_args) == 0
        async with engine.connect() as connection:
            rungs = list(
                await connection.scalars(
                    sa.text(
                        "SELECT r.rung::text FROM validity_gate_runs r "
                        "JOIN job_submissions j ON j.job_id = r.job_id "
                        "WHERE j.submitted_by = :user ORDER BY r.requested_at"
                    ),
                    {"user": user_id},
                )
            )
        assert rungs == ["nop", "oracle"]
    finally:
        await dispose_engine()
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                {"user": user_id},
            )
            await connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = ANY(:tasks)"),
                {"tasks": [original, fork, other]},
            )
            await connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )


async def test_nop_batch_queues_unmeasured_gate_row_and_skips_clean_nop(
    engine, database_url, monkeypatch, capsys
) -> None:
    user_id = f"batch-null-user-{uuid4()}"
    org = f"batch-null-org-{uuid4()}"
    unmeasured, clean_nop = uuid4(), uuid4()
    digests = {
        unmeasured: "sha256:" + "4" * 64,
        clean_nop: "sha256:" + "5" * 64,
    }
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role) VALUES (:user, 'contributor'::role)"
            ),
            {"user": user_id},
        )
        for task_id, name in ((unmeasured, "unmeasured"), (clean_nop, "clean-nop")):
            await connection.execute(
                sa.text(
                    "INSERT INTO tasks (task_id, org, name, version, digest, "
                    "archive_digest, state, contributor_id, title, domain) "
                    "VALUES (:task, :org, :name, 1, :digest, :digest, "
                    "'draft'::review_state, :user, :name, 'test')"
                ),
                {
                    "task": task_id,
                    "org": org,
                    "name": name,
                    "digest": digests[task_id],
                    "user": user_id,
                },
            )
        # Ingest creates this authoritative row before either gate rung has
        # executed. Its nullable measurements must mean "queue nop", not SQL
        # UNKNOWN that disappears behind a negated clean-nop predicate.
        await connection.execute(
            sa.text(
                "INSERT INTO validity_gate_results (task_id, digest) "
                "VALUES (:unmeasured, :unmeasured_digest), "
                "(:clean_nop, :clean_nop_digest)"
            ),
            {
                "unmeasured": unmeasured,
                "unmeasured_digest": digests[unmeasured],
                "clean_nop": clean_nop,
                "clean_nop_digest": digests[clean_nop],
            },
        )
        await connection.execute(
            sa.text(
                "UPDATE validity_gate_results SET nop_reward = 0.0, "
                "nop_exceptions = 0 WHERE task_id = :task"
            ),
            {"task": clean_nop},
        )

    monkeypatch.setenv("GE_API_DATABASE_URL", database_url)
    await dispose_engine()
    args = build_parser().parse_args(
        [
            "gate",
            "--all",
            "--limit",
            "10",
            "--org",
            org,
            "--as-user",
            user_id,
        ]
    )
    try:
        assert await _run_gate_all(args) == 0
        async with engine.connect() as connection:
            rows = list(
                (
                    await connection.execute(
                        sa.text(
                            "SELECT r.task_id, r.rung::text FROM validity_gate_runs r "
                            "JOIN job_submissions j ON j.job_id = r.job_id "
                            "WHERE j.submitted_by = :user"
                        ),
                        {"user": user_id},
                    )
                ).tuples()
            )
        assert rows == [(unmeasured, "nop")]
        output = capsys.readouterr().out
        assert "queued  1 gate rungs" in output
        assert "awaiting 1 paid oracle authorizations" in output
    finally:
        await dispose_engine()
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                {"user": user_id},
            )
            await connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = ANY(:tasks)"),
                {"tasks": [unmeasured, clean_nop]},
            )
            await connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )


async def test_single_gate_only_authorizes_oracle_after_bounded_opt_in(
    engine, database_url, monkeypatch
) -> None:
    user_id = f"single-gate-user-{uuid4()}"
    org = f"single-gate-org-{uuid4()}"
    nop_only, paid, over_cap, cap_without_opt_in = (uuid4() for _ in range(4))
    tasks = (nop_only, paid, over_cap, cap_without_opt_in)
    digests = {
        task_id: "sha256:" + digit * 64
        for task_id, digit in zip(tasks, "6789", strict=True)
    }
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role) VALUES (:user, 'contributor'::role)"
            ),
            {"user": user_id},
        )
        for index, task_id in enumerate(tasks):
            await connection.execute(
                sa.text(
                    "INSERT INTO tasks (task_id, org, name, version, digest, "
                    "archive_digest, state, contributor_id, title, domain) "
                    "VALUES (:task, :org, :name, 1, :digest, :digest, "
                    "'draft'::review_state, :user, :name, 'test')"
                ),
                {
                    "task": task_id,
                    "org": org,
                    "name": f"single-{index}",
                    "digest": digests[task_id],
                    "user": user_id,
                },
            )

    monkeypatch.setenv("GE_API_DATABASE_URL", database_url)
    await dispose_engine()
    try:
        nop_args = build_parser().parse_args(
            ["gate", str(nop_only), "--as-user", user_id]
        )
        assert await _run_gate(nop_args) == 0

        paid_args = build_parser().parse_args(
            [
                "gate",
                str(paid),
                "--as-user",
                user_id,
                "--include-oracle",
                "--estimated-usd",
                "0.25",
                "--max-oracle-usd",
                "0.25",
            ]
        )
        assert await _run_gate(paid_args) == 0

        over_cap_args = build_parser().parse_args(
            [
                "gate",
                str(over_cap),
                "--as-user",
                user_id,
                "--include-oracle",
                "--estimated-usd",
                "0.25",
                "--max-oracle-usd",
                "0.24",
            ]
        )
        assert await _run_gate(over_cap_args) == 2

        invalid_args = build_parser().parse_args(
            [
                "gate",
                str(cap_without_opt_in),
                "--as-user",
                user_id,
                "--max-oracle-usd",
                "1.00",
            ]
        )
        assert await _run_gate(invalid_args) == 2

        async with engine.connect() as connection:
            rows = list(
                (
                    await connection.execute(
                        sa.text(
                            "SELECT r.task_id, r.oracle_authorized, j.estimated_usd "
                            "FROM validity_gate_runs r "
                            "JOIN job_submissions j ON j.job_id = r.job_id "
                            "WHERE j.submitted_by = :user"
                        ),
                        {"user": user_id},
                    )
                ).tuples()
            )
        assert {
            task_id: (authorized, estimate) for task_id, authorized, estimate in rows
        } == {
            nop_only: (False, 0.0),
            paid: (True, 0.25),
        }
    finally:
        await dispose_engine()
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                {"user": user_id},
            )
            await connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = ANY(:tasks)"),
                {"tasks": list(tasks)},
            )
            await connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )


async def test_credentials_import_forwards_the_configured_cap_and_reports_a_full_vault(
    monkeypatch, capsys
) -> None:
    """Codex (PR 427): the CLI import honours the deployment's cap instead of
    the default, and a full vault is a per-row refusal, not a crash."""
    from ge_api.services import credential_import
    from ge_api.services.credentials import CredentialLimitExceeded

    captured: dict[str, object] = {}

    @asynccontextmanager
    async def fake_scope():
        yield SimpleNamespace()

    settings = api_cli.get_settings().model_copy(update={"max_credentials_per_user": 7})
    monkeypatch.setattr(api_cli, "get_settings", lambda: settings)
    monkeypatch.setattr(api_cli, "session_scope", fake_scope)
    monkeypatch.setattr(api_cli, "build_secret_store", lambda _settings: object())
    monkeypatch.setattr(
        api_cli,
        "_ensure_user",
        lambda session, user: _async_value(SimpleNamespace(user_id=user)),
    )

    async def fake_import(session, store, **kwargs):
        captured.update(kwargs)
        return credential_import.ImportReport(
            outcomes=[
                credential_import.ImportOutcome(
                    source="keychain",
                    provider="anthropic",
                    kind="oauth_subscription",
                    label="Claude",
                    status="skipped",
                    detail="dry run",
                )
            ]
        )

    monkeypatch.setattr(api_cli, "import_credentials", fake_import)
    args = build_parser().parse_args(["credentials", "import", "--dry-run"])
    assert await api_cli._run_credentials_import(args) == 0
    capsys.readouterr()
    assert captured["max_credentials"] == 7

    # The import itself: a cap refusal is one refused row, and the sweep continues.
    candidate = SimpleNamespace(
        source="keychain",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="Claude",
        secret="sk-ant-oat01-full-vault-A9x_Kd3Qw8Ex2m",
        expires_at=None,
    )
    monkeypatch.setattr(
        credential_import, "discover", lambda include_env=False: [candidate, candidate]
    )

    async def refuse(*args, **kwargs):
        raise CredentialLimitExceeded("at most 7 active credentials per user")

    monkeypatch.setattr(credential_import, "register_credential", refuse)
    report = await credential_import.import_credentials(
        SimpleNamespace(),
        object(),
        user_id="dev-contributor",
        salt="s",
        max_credentials=7,
    )
    assert [o.status for o in report.outcomes] == ["refused", "refused"]
    assert "at most 7" in (report.outcomes[0].detail or "")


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

        async def scalars(self, statement):
            """The submitted task has no generated-origin row."""
            return []

        async def get(self, _model, _id):
            """The task row `job-submit` names."""
            return SimpleNamespace(
                task_id=task_id,
                qualified_name="acme/widget",
                version="1",
                digest="sha256:" + "a" * 64,
                archive_digest=None,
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
