"""An ordinary launch on a saved key shares that key's lock with other launches."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from ge_api.db.tables import Task, UserCredential
from ge_api.services import jobs
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.config import MeterSettings
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility


class _Held(Exception):
    """The launch reached the key's lock."""


def _key() -> UserCredential:
    """A live OpenRouter key, shaped as the settings page saves it."""
    return UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/openrouter-1",
    )


async def test_a_launch_through_the_gateway_shares_the_keys_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The launch waits for a change to its key, never for another launch on it."""
    key = _key()
    session: Any = AsyncMock()
    session.get.return_value = key
    route: Any = SimpleNamespace(
        plan=SimpleNamespace(gateway_model="openrouter/deepseek/deepseek-v4.1-flash"),
        credential_id=key.credential_id,
        deployment_alias=None,
        judge_model=None,
    )
    lock = AsyncMock(side_effect=_Held)
    for name, value in {
        "_byok_launch_row": lambda *_, **__: SimpleNamespace(id="openrouter"),
        "_litellm_byok_intent": AsyncMock(return_value=route),
        "_with_catalog_facts": AsyncMock(return_value=route),
        "_with_compaction": lambda intent, *_: intent,
        "_launch_estimate_usd": lambda *_, **__: (0.0, 0.0, 0.0),
        "_refuse_a_gateway_tier_without_effort": AsyncMock(),
        "lock_credential_admission_scope": lock,
    }.items():
        monkeypatch.setattr(jobs, name, value)
    digest = "sha256:" + "a" * 64
    with pytest.raises(_Held):
        await jobs.submit_task_job(
            session,
            Task(
                task_id=uuid4(),
                org="owner",
                name="task",
                version=1,
                digest=digest,
                archive_digest=digest,
                contributor_id="owner",
                state=ReviewState.DRAFT,
                visibility=TaskVisibility.PRIVATE,
            ),
            may_spend_owner_keys=True,
            meter=NoopCostMeter(MeterSettings(default_max_job_usd=10.0)),
            model_catalogs=(),
            agents=["pi"],
            models=["openrouter/deepseek/deepseek-v4.1-flash"],
            credential_id=key.credential_id,
            platform_gateway=MagicMock(),
            harness_registry=MagicMock(),
            catalogs=MagicMock(),
            cheaperinference_byok_enabled=True,
            submitted_by="owner",
            environment="gcpbatch",
            run_group_id=uuid4(),
        )
    lock.assert_awaited_once_with(session, credential_id=key.credential_id, shared=True)


async def test_a_priced_direct_route_shares_the_keys_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The launch or retry holds the key to its enqueue, beside any other launch."""
    key, session = _key(), AsyncMock()
    lock = AsyncMock()
    monkeypatch.setattr(jobs, "lock_credential_admission_scope", lock)
    await jobs._hold_route_admission(session, key, "vault/openrouter-1")
    lock.assert_awaited_once_with(session, credential_id=key.credential_id, shared=True)
