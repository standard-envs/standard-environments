"""Harbor checks routes: who may press, who may read the card, and what it reads."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    HarborCheckRun,
    JobSubmission,
    Task,
    UserCredential,
    UserPluginPick,
)
from ge_api.services import harbor_checks
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import write_bundle
from ge_core.harbor_checks import LineItem
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import RunStatus

MIGRATION = (
    Path(__file__).parents[1] / "migrations/versions/20261111_harbor_check_runs.py"
)


async def _task(session, bundle_storage, tmp_path, users) -> Task:
    """An ingested task authored by the contributor."""
    author = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    result = await ingest_bundle(
        session, bundle_storage, author, write_bundle(tmp_path / "bundle")
    )
    return result.task


#: A claude-code pick as Settings' picker saves it (`CODEX_PICK` in the plugin tests).
CLAUDE_PICK = {
    "agent": "claude-code",
    "model": "anthropic/claude-sonnet-5-5",
    "picked_model": "claude-sonnet-5-5",
}


async def _save_pick(session, user_id: str, credential_id: UUID, **pick) -> None:
    """Save *user_id*'s Harbor checks pick on *credential_id*, claude-code
    by default."""
    session.add(
        UserPluginPick(
            user_id=user_id,
            plugin="harbor-checks",
            role="checker",
            credential_id=credential_id,
            **{"agent_options": {}, **CLAUDE_PICK, **pick},
        )
    )
    await session.flush()


async def _claude(session, user_id: str, *, pick: bool = True) -> UserCredential:
    """A verified Claude subscription credential for *user_id*, saved as their checker
    pick unless *pick* is false."""
    credential = UserCredential(
        user_id=user_id,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="harbor-checks",
        secret_ref=f"test:checks-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="test credential",
    )
    session.add(credential)
    await session.flush()
    if pick:
        await _save_pick(session, user_id, credential.credential_id)
    return credential


async def _finish(session, job_id: UUID, *, passed: bool) -> None:
    """Record a run as the worker does when its job ends."""
    job = await session.get(JobSubmission, job_id)
    job.status = RunStatus.SUCCEEDED if passed else RunStatus.FAILED
    run = await session.get(HarborCheckRun, job_id)
    run.passed = passed
    run.recorded_at = datetime.now(UTC)
    # A later press is a later transaction; this test's presses share one `now()`.
    run.created_at -= timedelta(minutes=1)
    await session.flush()


def _admit_on(
    monkeypatch,
    admitted: list[tuple[str, str | None, object]],
    kwargs: dict[str, object],
) -> None:
    """The press's lane admission, recording each lane, gateway and subject."""

    async def admit(selection, *, task, gateway=None, **_kwargs):
        """Admit *selection* as `resolve_sandbox` would, with fixed kwargs."""
        admitted.append((selection.provider, gateway, task))
        return selection.provider, dict(kwargs)

    monkeypatch.setattr(
        "ge_api.routers.harbor_checks.resolve_sandbox", admit, raising=False
    )


def _migration():
    """The Harbor checks migration module, loaded from its file."""
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_void_oracle_says_when_its_grader_needed_a_judge_none_could_be() -> None:
    """The Oracle line names the missing judge instead of a bare `void`."""
    from ge_api.services.harbor_checks import UNJUDGED_ORACLE, with_judge_reason

    lines = [LineItem(2, "oracle", "Oracle", False, "void")]

    assert [
        line.result for line in with_judge_reason(lines, needed=True, judge=None)
    ] == [UNJUDGED_ORACLE]
    assert with_judge_reason(lines, needed=True, judge="codex · gpt-6-luna") == lines
    assert with_judge_reason(lines, needed=False, judge=None) == lines


async def test_a_saved_native_pick_readmits_its_catalog_bound_option() -> None:
    """`_checker_kwargs` re-admits a saved checker pick's catalog-bound option with
    no catalog in hand, so a saved codex level survives the press (Code rule 5)."""
    from ge_api.services.harbor_checks import _checker_kwargs
    from ge_api.services.plugin_runs import PluginPick

    pick = PluginPick(
        "codex", "openai/gpt-5.6-sol", None, {"reasoning_effort": "high"}, None
    )
    kwargs = await _checker_kwargs(None, None, "codex", pick, None)  # type: ignore[arg-type]
    assert kwargs == {"reasoning_effort": "high"}


async def test_an_own_key_checker_admits_its_level_against_its_keys_listing(
    monkeypatch,
) -> None:
    """A checker on a DeepSeek key reads that key's tiers, as a run on it does."""
    from ge_api.services.harbor_checks import _checker_kwargs
    from ge_api.services.plugin_runs import PluginPick
    from ge_core.ports.model_gateway import CatalogModel

    served = AsyncMock(
        return_value=(
            CatalogModel(
                provider_model_id="deepseek-flash",
                harbor_model_name="deepseek/deepseek-flash",
                display_name="DeepSeek Flash",
                efforts=("high", "low", "max"),
                provider="deepseek",
            ),
        )
    )
    monkeypatch.setattr(harbor_checks, "gateway_option_models", served)
    key = object()
    pick = PluginPick(
        "codex", "deepseek/deepseek-flash", None, {"reasoning_effort": "max"}, None
    )

    kwargs = await _checker_kwargs(
        None,  # type: ignore[arg-type]
        None,
        "codex",
        pick,
        "deepseek/deepseek-flash",
        credential=key,  # type: ignore[arg-type]
    )

    assert kwargs == {"reasoning_effort": "max"}
    assert served.await_args.kwargs["credential"] is key


def _checks_scene(monkeypatch, gate: AsyncMock) -> AsyncMock:
    """Harbor checks for one pick up to its lane admission, every step but *gate*
    passing; returns the spend ceiling."""
    key = uuid4()
    credential = UserCredential(
        credential_id=key,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
    )
    ceiling = AsyncMock()
    for name, value in {
        "_latest": AsyncMock(return_value=None),
        "_ladder_active": AsyncMock(return_value=False),
        "checker_of": lambda _pick: ("claude-code", "sonnet", key),
        "read_credential": AsyncMock(return_value=credential),
        "picked_model": lambda *_: SimpleNamespace(cli_model="sonnet", name="sonnet"),
        "picks_through_gateway": lambda *_: False,
        "select_credentials_for_job": AsyncMock(
            return_value={CredentialRole.AGENT: credential}
        ),
        "_checker_kwargs": AsyncMock(return_value={}),
        "enforce_ceiling": ceiling,
        "admit_launch": gate,
    }.items():
        monkeypatch.setattr(harbor_checks, name, value)
    return ceiling


async def _checks(session: MagicMock, admit: AsyncMock, meter: object) -> None:
    """Press Harbor checks on one task as its pick's owner."""
    await harbor_checks.enqueue_harbor_checks(
        session,
        SimpleNamespace(
            task_id=uuid4(),
            draft_revision_id=None,
            archive_digest="sha256:" + "a" * 64,
            digest="digest",
        ),
        submitted_by="owner",
        pressed_by="owner",
        meter=meter,
        environment="gcpbatch",
        admit=admit,
        pick=SimpleNamespace(picked_model=None),
        estimated_usd=1.5,
    )


async def test_a_spent_organization_admits_no_harbor_checks(monkeypatch) -> None:
    """The prepaid gate reads the pick owner's balance after the spend ceiling, and its
    refusal comes before the lane is admitted or any row is added."""
    gate = AsyncMock(
        side_effect=SpendRefused(CeilingDecision(allowed=False, estimated_usd=0.0))
    )
    ceiling = _checks_scene(monkeypatch, gate)
    session, admit, meter = MagicMock(), AsyncMock(), object()

    with pytest.raises(SpendRefused):
        await _checks(session, admit, meter)

    ceiling.assert_awaited_once_with(meter, user_id="owner", estimated_usd=1.5)
    gate.assert_awaited_once_with(session, user_id="owner")
    admit.assert_not_awaited()
    session.add.assert_not_called()


async def test_harbor_checks_are_filed_under_the_organization_they_read(
    monkeypatch,
) -> None:
    """The job gets the organization the gate read, so a switch mid-request cannot
    move the bill."""
    checked = uuid4()
    _checks_scene(monkeypatch, AsyncMock(return_value=checked))
    session = MagicMock(flush=AsyncMock())
    admit = AsyncMock(return_value=({}, {}))

    await _checks(session, admit, object())

    [job, *_] = [call.args[0] for call in session.add.call_args_list]
    assert job.organization_id == checked
