"""The logins picked in the team panel, from the names the app writes to live steps."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_gcp_batch_start_sh import _docker, _phase

import ge_worker.service as worker_service
from ge_api.db.tables import UserCredential
from ge_api.services.start_env import agent_login_env, judge_login_env
from ge_core.gcp_batch.manifest import SecretPayload
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live import vm
from ge_core.live_relay import LiveRelayReader
from ge_core.models.credential import CredentialKind, CredentialProvider


async def test_a_picked_agents_and_judges_logins_are_masked_in_the_live_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker sends both as the machine's secrets, so a launcher that prints its
    `.env` shows neither."""
    judge = UserCredential(
        credential_id=uuid4(),
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
    )
    env: dict[str, Any] = agent_login_env(
        "lead", "codex", uuid4(), CredentialProvider.OPENAI, CredentialKind.API_KEY
    ) | (judge_login_env(judge) or {})
    logins = {
        "TEAM_SEAT_LEAD_KEY": "made-up-agent-login",
        "JUDGE_ENV_CLAUDE_CODE_OAUTH_TOKEN": "made-up-judge-login",
    }

    async def resolve(*_: Any, env: dict[str, Any], **__: Any) -> tuple[Any, set[Any]]:
        """The vault's answer for each name that picked a login."""
        return {name: logins[name] for name in env if "credential" in env[name]}, set()

    monkeypatch.setattr(worker_service, "resolve_start_env", resolve)
    monkeypatch.setattr(
        worker_service, "resolve_task_secrets", AsyncMock(return_value=({}, set()))
    )
    job: Any = SimpleNamespace(
        job_id=uuid4(),
        harbor_job_config={"start_sh": {"args": [], "env": env}},
        submitted_by="owner",
        workflow_run_id="run-1",
    )
    service: Any = SimpleNamespace(_services=SimpleNamespace(secrets=None))
    session: Any = None
    secrets, _ = await worker_service.JobService._task_secrets(
        service, session, job, set()
    )
    assert secrets == logins

    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0)
    trial = "jobs/its-own-name/task__one"
    then = f"""\
mkdir "{trial}/agent"
  echo '{{"agent": {{"name": "antigravity-cli"}}}}' > "{trial}/config.json"
  tail -n +2 {tmp_path}/state/dotenv > "{trial}/agent/antigravity-cli.txt"
  exit 0"""
    _docker(tmp_path, monkeypatch, folder="its-own-name", then=then)
    named = LocalNamedObjectStore(tmp_path / "named")
    manifest, _, _ = await _phase(
        tmp_path,
        args=[],
        named=named,
        env=env,
        secret=SecretPayload(task_secrets=secrets),
    )
    reader = LiveRelayReader(named, job_id=manifest.job_id, phase="agent")
    steps, _ = await reader.steps("task__one", after_sequence=0, after_step=0)
    assert str(steps[-1]["message"]).splitlines() == [
        "TEAM_SEAT_LEAD_URL=https://api.openai.com",
        "TEAM_SEAT_LEAD_KEY=[redacted:credential]",
        "TEAM_SEAT_LEAD_AUTH=provider",
        "JUDGE_ENV_CLAUDE_CODE_OAUTH_TOKEN=[redacted:credential]",
    ]
