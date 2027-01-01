"""Which refinement jobs may act for their owner while they run (STA-2051)."""

import pytest
from refinement_store_support import NOW, OWNER
from test_internal_refinement import FIRST, KEY
from test_refinement_access import CODEX, App
from test_refinement_access import app as app  # noqa: F401 -- fixture
from test_refinement_linear import _ask

from ge_api.db.tables import PluginSettings, TraceFolder, WorkflowRepository
from ge_api.services.refinement_jobs import (
    RefinementJobMissing,
    linear_job,
    live_refinement_job,
)
from ge_api.services.refinement_roles import RefinementRefused


async def _admit(app: App, role: str, may_write: bool) -> None:
    """Admit the first job with one role, for an owner who saved no Linear key."""
    await app.codex()
    answer = await _ask(app, roles={role: CODEX}, may_write=may_write)
    assert answer.status_code == 200
    app.store.expire_all()  # What follows is another request.


@pytest.mark.parametrize("phase,may_write", [("planner", False), ("builder", True)])
async def test_live_job_names_its_owner_and_phase_without_a_linear_key(
    app: App, phase: str, may_write: bool
) -> None:
    """A planner and a builder both pass, where the pinned-issue check still refuses."""
    await _admit(app, phase, may_write)
    started, found = await live_refinement_job(app.store, FIRST, KEY)
    assert (started.user_id, found) == (OWNER, phase)
    with pytest.raises(RefinementRefused, match="no usable Linear selection"):
        await linear_job(app.store, FIRST, KEY)


async def test_eval_job_is_refused(app: App) -> None:
    """An eval's builder may not push, which is what tells it from a refinement's."""
    await _admit(app, "builder", False)
    with pytest.raises(RefinementRefused) as refused:
        await live_refinement_job(app.store, FIRST, KEY)
    assert refused.value.code == "no-access"


@pytest.mark.parametrize("key", ["other", "", None])
async def test_only_the_jobs_own_key_passes(app: App, key: str | None) -> None:
    """A missing key is refused too, though None elsewhere means the service."""
    await _admit(app, "planner", False)
    with pytest.raises(RefinementJobMissing):
        await live_refinement_job(app.store, FIRST, key)


@pytest.mark.parametrize(
    "change,code",
    [
        ("ended", "job_ended"),
        ("expired", "job_ended"),
        ("inactive", "user_inactive"),
        ("owner", "workflow_missing"),
        ("plugin", "no-access"),
        ("folder", "repository_changed"),
    ],
)
async def test_a_job_that_lost_its_standing_is_refused(
    app: App, change: str, code: str
) -> None:
    """Each fact is read again on every call, not kept from the job's admission."""
    await _admit(app, "planner", False)
    if change == "ended":
        app.job().ended_at = NOW
    elif change == "expired":
        app.job().admitted_at = NOW.replace(year=2000)
    elif change == "inactive":
        app.active = False
    elif change == "owner":
        app.store.of(TraceFolder)[0].owner_id = "someone-else"
    elif change == "plugin":
        app.store.rows.append(
            PluginSettings(plugin="workflow-refinement", launch="off", updated_at=NOW)
        )
    else:
        app.store.of(WorkflowRepository)[0].folder = "another"
    with pytest.raises(RefinementRefused) as refused:
        await live_refinement_job(app.store, FIRST, KEY)
    assert refused.value.code == code
