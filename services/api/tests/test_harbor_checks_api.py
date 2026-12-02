"""Harbor checks routes: who may press, who may read the card, and what it reads."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_draft_gate_api import _create_draft

from ge_api.db.tables import (
    HarborCheckRun,
    JobCredential,
    JobEnv,
    JobGatewayRoute,
    JobSubmission,
    Submission,
    Task,
    UserCredential,
    UserPluginPick,
    ValidityGateRun,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.jobs import publish_org
from ge_api.services.live_changes import readable_subjects
from ge_api.testing import allow_only_lanes, as_user, write_bundle
from ge_core.gcp_batch.manifest import GRADED_IN_PLACE
from ge_core.harbor_checks import CHECKS_CONFIG_KEY, LineItem
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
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


def _subjects_query() -> str:
    """The migration's subject query for one written `harbor_check_runs` row."""
    return _migration()._SUBJECTS












def _count_draft_reads(monkeypatch, authoring) -> list[UUID]:
    """Record each per-draft read rule call the live-subject check makes."""
    real = authoring._draft_row
    calls: list[UUID] = []

    async def counting(session, principal, draft_id, **kwargs):
        """Count the read, then do it."""
        calls.append(draft_id)
        return await real(session, principal, draft_id, **kwargs)

    monkeypatch.setattr(authoring, "_draft_row", counting)
    return calls








#: A verifier forwarding the launch's judge, as an AI-judged grader's task.toml does.
JUDGED_VERIFIER = """
[verifier.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-}"
REWARDKIT_MODEL = "${REWARDKIT_MODEL:-}"
"""


async def _judged_task(session, bundle_storage, tmp_path, users) -> Task:
    """An ingested task whose verifier forwards the launch's judge."""
    root = write_bundle(tmp_path / "judged")
    (root / "task.toml").write_text((root / "task.toml").read_text() + JUDGED_VERIFIER)
    author = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    return (await ingest_bundle(session, bundle_storage, author, root)).task


async def _job_facts(session, job_id: UUID) -> tuple[dict[str, str], dict]:
    """A job's env selectors and its credentials by role."""
    env = await session.scalars(sa.select(JobEnv).where(JobEnv.job_id == job_id))
    bound = await session.scalars(
        sa.select(JobCredential).where(JobCredential.job_id == job_id)
    )
    return {row.name: row.value for row in env}, {
        CredentialRole(row.role): row.credential_id for row in bound
    }








def test_a_void_oracle_says_when_its_grader_needed_a_judge_none_could_be() -> None:
    """The Oracle line names the missing judge instead of a bare `void`."""
    from ge_api.services.harbor_checks import UNJUDGED_ORACLE, with_judge_reason

    lines = [LineItem(2, "oracle", "Oracle", False, "void")]

    assert [
        line.result for line in with_judge_reason(lines, needed=True, judge=None)
    ] == [UNJUDGED_ORACLE]
    assert with_judge_reason(lines, needed=True, judge="codex · gpt-6-luna") == lines
    assert with_judge_reason(lines, needed=False, judge=None) == lines


async def _set_switch(client, users, launch: str, **pick) -> dict:
    """An admin saves Harbor checks' switch, with *pick* as the shared one."""
    response = await client.put(
        "/settings/harbor-checks/admin",
        json={"launch": launch, **pick},
        headers=as_user(users["admin"]),
    )
    assert response.status_code == 200, response.text
    return response.json()


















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












