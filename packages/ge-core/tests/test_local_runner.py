"""The runner's one hard requirement: survive our own restart (SPEC 8.7).

`harbor_bin` is pointed at a stand-in shell command so these exercise the
durability machinery -- handle file, exit code, resume -- without needing
Harbor, Docker, or a model key. What is under test is our plumbing; what
happens inside a real run is Harbor's business (D11).
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.models.credential import (
    PROVIDER_ENV_SURFACE,
    CredentialKind,
    CredentialProvider,
    env_for,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import JobRunner, JobSpec, RunStatus


def _spec(**overrides) -> JobSpec:
    base = {
        "job_id": uuid4(),
        "harbor_job_config": {
            "agents": [{"name": "claude-code"}],
            "n_attempts": 2,
        },
    }
    return JobSpec(**(base | overrides))


async def _await_terminal(runner: LocalHarborRunner, handle, *, timeout: float = 10.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        handle = await runner.status(handle)
        if handle.status in (RunStatus.SUCCEEDED, RunStatus.FAILED):
            return handle
        await asyncio.sleep(0.05)
    raise AssertionError(f"job never finished; last status {handle.status}")


def test_satisfies_the_port(tmp_path: Path) -> None:
    assert isinstance(LocalHarborRunner(tmp_path), JobRunner)


async def test_submit_writes_a_config_harbor_can_read(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec()

    handle = await runner.submit(spec)
    config = yaml.safe_load((runner.job_dir(spec.job_id) / "job.yaml").read_text())

    # job_name and jobs_dir are pinned by us: Harbor defaults job_name to a
    # timestamp, which two jobs in the same second would collide on.
    assert config["job_name"] == str(spec.job_id)
    assert config["jobs_dir"] == "jobs"
    assert config["n_attempts"] == 2  # our fields pass through untouched
    assert handle.status is RunStatus.RUNNING


async def test_the_run_is_non_interactive(tmp_path: Path) -> None:
    """A queued job has nobody to answer Harbor's env-access prompt.

    A task that *interpolates a host variable* in `[environment.env]`,
    `[verifier.env]` or `[solution.env]` -- every apex task, since that is how
    the judge's credentials reach the grader -- makes `harbor run` list the
    variables and ask "Proceed? (Y/n)". The child's stdin is /dev/null, so
    without `--yes` the read hits EOF and the job dies as `harbor exited 1`
    with nothing in our log naming a prompt. Cost ticket 015 its first gate
    rung; this is what stops it costing the next one.

    Declaring the table is not the trigger -- interpolating a host variable in
    it is -- but that distinction belongs in the runner's comment rather than
    in an assertion here: the flag has to be on the command line either way,
    and asserting on argv is what survives a Harbor release changing when it
    decides to ask.
    """
    recorder = tmp_path / "argv"
    stub = tmp_path / "harbor-stub"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {recorder}\n')
    stub.chmod(0o755)
    runner = LocalHarborRunner(tmp_path, harbor_bin=str(stub))
    spec = _spec()

    handle = await _await_terminal(runner, await runner.submit(spec))

    assert handle.status is RunStatus.SUCCEEDED
    assert "--yes" in recorder.read_text().splitlines()


async def test_a_successful_run_reaches_succeeded(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    handle = await _await_terminal(runner, await runner.submit(_spec()))

    assert handle.status is RunStatus.SUCCEEDED
    assert handle.finished_at is not None


async def test_a_failing_run_reports_the_exit_code(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="false")

    handle = await _await_terminal(runner, await runner.submit(_spec()))

    assert handle.status is RunStatus.FAILED
    assert "exited 1" in (handle.error or "")


async def test_status_survives_a_restart(tmp_path: Path) -> None:
    """The point of the handle file.

    A second runner instance -- standing in for the process that comes back
    after a deploy -- must be able to report on a job it never launched.
    """
    original = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec()
    handle = await original.submit(spec)
    await _await_terminal(original, handle)

    restarted = LocalHarborRunner(tmp_path, harbor_bin="true")
    recovered = restarted.read_handle(spec.job_id)

    assert recovered is not None
    assert (await restarted.status(recovered)).status is RunStatus.SUCCEEDED


async def test_collect_returns_harbors_result_verbatim(tmp_path: Path) -> None:
    """Category A: the payload is stored whole, not shredded (SPEC 7.1)."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec()
    handle = await _await_terminal(runner, await runner.submit(spec))

    result = {
        "id": str(uuid4()),
        "n_total_trials": 3,
        "stats": {"n_completed_trials": 3, "cost_usd": 1.25},
        "a_field_we_never_modelled": True,
    }
    assert handle.output_dir is not None
    handle.output_dir.mkdir(parents=True, exist_ok=True)
    (handle.output_dir / "result.json").write_text(json.dumps(result))

    assert await runner.collect(handle) == result


async def test_collect_before_the_result_exists_raises(tmp_path: Path) -> None:
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    handle = await runner.submit(_spec())

    with pytest.raises(FileNotFoundError):
        await runner.collect(handle)


async def test_cancel_marks_the_job_cancelled(tmp_path: Path) -> None:
    slow = tmp_path / "slow-harbor"
    slow.write_text("#!/bin/sh\nsleep 30\n")
    slow.chmod(0o755)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(slow))
    handle = await runner.submit(_spec())

    cancelled = await runner.cancel(handle)

    assert cancelled.status is RunStatus.CANCELLED
    assert runner.read_handle(handle.job_id).status is RunStatus.CANCELLED


# ── credential injection (ticket 101, SPEC 5.3c) ───────────────────────────


def _oauth_material():
    return env_for(
        CredentialProvider.ANTHROPIC,
        CredentialKind.OAUTH_SUBSCRIPTION,
        "sk-ant-oat01-" + "A9x_Kd3" * 8,
    )


def test_a_byo_credential_beats_an_inherited_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Layer 1 is the hazard: a developer with the key exported in their shell.

    Dictionary order decided this before the credential got its own field, so
    this is the test that keeps "the run is billed to what it recorded" true
    rather than incidental.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-inherited-from-the-shell")
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(credential=_oauth_material())

    env = runner._child_env(spec)

    assert "ANTHROPIC_API_KEY" not in env
    assert env["CLAUDE_FORCE_OAUTH"] == "1"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"].startswith("sk-ant-oat01-")


def test_a_byo_credential_beats_the_platform_virtual_key(tmp_path: Path) -> None:
    """`litellm_key` overwrites `OPENAI_API_KEY` unconditionally (D10).

    A BYO OpenAI credential has to win that, or a contributor self-testing on
    their own subscription silently spends the platform's balance.
    """
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(
        litellm_key="sk-litellm-virtual-key-for-this-run",
        credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.API_KEY,
            "sk-proj-" + "Lb4Rt8v" * 7,
        ),
    )

    env = runner._child_env(spec)

    assert env["OPENAI_API_KEY"].startswith("sk-proj-")
    # The virtual key is still exported under its own name: attribution needs
    # it even when the model traffic does not route through the proxy.
    assert env["LITELLM_KEY"] == "sk-litellm-virtual-key-for-this-run"


def test_a_platform_run_is_unchanged(tmp_path: Path) -> None:
    """No credential means the D10 path behaves exactly as it did."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    spec = _spec(litellm_key="sk-litellm-virtual")

    env = runner._child_env(spec)

    assert env["OPENAI_API_KEY"] == "sk-litellm-virtual"
    assert spec.credential_source is CredentialSource.PLATFORM


def test_a_codex_blob_lands_as_an_owner_only_file(tmp_path: Path) -> None:
    """Harbor's codex agent reads a path, not a variable (codex.py:1301).

    Without this the only way to give it an OAuth credential is
    `CODEX_FORCE_AUTH_JSON` falling back to the operator's `~/.codex/auth.json`
    -- which ignores whose job it is, and is the backdoor the vault closes.
    """
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    blob = '{"auth_mode": "chatgpt", "tokens": {"access_token": "abcdefgh"}}'
    spec = _spec(
        credential=env_for(
            CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION, blob
        )
    )

    env = runner._child_env(spec, runner.job_dir(spec.job_id))

    path = Path(env["CODEX_AUTH_JSON_PATH"])
    assert path.read_text() == blob
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert "OPENAI_API_KEY" not in env


def test_the_recorded_tier_follows_what_was_injected(tmp_path: Path) -> None:
    """013's column comes from the spec, never from what a trial claims."""
    assert _spec().credential_source is CredentialSource.UNKNOWN
    assert _spec(credential=_oauth_material()).credential_source is (
        CredentialSource.BYO_OAUTH
    )


def test_a_platform_run_inherits_no_provider_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default case, and the one that was wide open.

    A run with no BYO credential used to inherit whatever the worker's own
    environment held. On a machine with `CODEX_FORCE_AUTH_JSON=1` — which is
    how you configure Harbor to use a local `auth.json` — every job on that
    host silently spent the operator's subscription while recording `platform`
    or `unknown`, because nothing in our bookkeeping noticed.

    Unsetting only what the *selected* credential names closes this for BYO
    runs and leaves it open for every user who has stored nothing, which is
    most of them. So the whole declared surface is stripped from layer 1.
    """
    for name in PROVIDER_ENV_SURFACE:
        monkeypatch.setenv(name, f"operator-value-for-{name}")
    monkeypatch.setenv("PATH", "/usr/bin")
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    env = runner._child_env(_spec())

    assert [name for name in PROVIDER_ENV_SURFACE if name in env] == []
    # Everything Harbor actually needs survives; this is a subtraction of one
    # declared set, not a scrubbed environment.
    assert env["PATH"] == "/usr/bin"


def test_extra_env_can_still_set_a_provider_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stripping layer 1 must not remove the deliberate per-job override.

    `extra_env` is a caller's explicit choice for one job; the inherited
    environment is an accident of whichever machine the worker runs on. Only
    the second is a hazard, and only the second is removed.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-inherited")
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")

    env = runner._child_env(_spec(extra_env={"ANTHROPIC_API_KEY": "sk-ant-chosen"}))

    assert env["ANTHROPIC_API_KEY"] == "sk-ant-chosen"


def test_credential_material_never_prints_its_values() -> None:
    """It rides on `JobSpec` through a launch guarded by `logger.exception`.

    stdlib logging does not print frame locals; rich, Sentry, and pytest's long
    traceback all do. The repr is what makes the leak independent of which
    formatter happens to be installed.
    """
    material = _oauth_material()
    for rendered in (repr(material), str(material)):
        assert "sk-ant-oat01-" not in rendered
        assert "CLAUDE_CODE_OAUTH_TOKEN" in rendered
        assert "byo_oauth" in rendered
