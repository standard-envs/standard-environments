"""The first planning job fixes a round's Linear references without granting access."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from credential_vault_support import stored_key
from google_identity_support import JOB, SERVICE
from refinement_store_support import NOW, OWNER
from repo_sources_api_support import OLLAMA
from test_internal_refinement import FIRST, SECOND, _asked, _code
from test_refinement_access import CODEX, App
from test_refinement_access import app as app  # noqa: F401 -- fixture
from test_refinement_runs import _run

from ge_api.db.tables import (
    RefinementJob,
    RefinementJobRole,
    RefinementRound,
    UserCredential,
    UserPluginCredential,
)
from ge_api.services.refinement_jobs import JobAdmission
from ge_core.models.credential import CredentialProvider

TARGETS = ["EX-2", "https://linear.app/example/project/demo", "EX-2"]
PLANNING = {"roles": {"planner": CODEX}, "may_write": False}


def _select(app: App) -> tuple[UserPluginCredential, UserCredential]:
    """Select the owner's Linear key on the Workflow refinement card."""
    key = stored_key(CredentialProvider.LINEAR, secret_ref="file:" + "a" * 32)
    pick = UserPluginCredential(
        user_id=OWNER,
        plugin="workflow-refinement",
        slot="linear",
        credential_id=key.credential_id,
    )
    app.store.rows.extend((pick, key))
    return pick, key


async def _ask(app: App, job: UUID = FIRST, **fields: Any) -> httpx.Response:
    """Send an initial plan or revision through the service-only route."""
    body = _asked(job_id=str(job), **(PLANNING | fields))
    return await app.call("", body, key=None, account=SERVICE)


async def test_master_keeps_the_original_request_and_key_version(app: App, caplog):
    """Changing the key between a lost answer and a retry cannot redirect the round."""
    model = await app.codex()
    pick, key = _select(app)
    original = key.secret_ref
    answer = await _ask(app, linear_targets=TARGETS)
    assert answer.status_code == 200
    assert set(answer.json()) == {
        "job_id",
        "repository_id",
        "repository",
        "folder",
        "commit",
    }
    (saved,) = app.store.of(RefinementRound)
    assert saved.linear_job_id == FIRST
    assert saved.linear_targets == TARGETS
    assert app.role("planner").credential_id == model.credential_id

    key.secret_ref = "file:" + "b" * 32
    assert (await _ask(app, linear_targets=TARGETS)).json() == answer.json()
    replacement = stored_key(
        CredentialProvider.LINEAR, secret_ref="file:" + "c" * 32, label="other"
    )
    app.store.rows.append(replacement)
    pick.credential_id = replacement.credential_id
    assert (await _ask(app, SECOND)).status_code == 200
    assert (saved.linear_credential_id, saved.linear_secret_ref) == (
        key.credential_id,
        original,
    )
    assert saved.linear_targets == TARGETS
    for text in (*TARGETS, original, str(key.credential_id)):
        assert text not in caplog.text


@pytest.mark.parametrize(
    "first", [{}, {"linear_targets": []}, {"linear_targets": TARGETS}]
)
@pytest.mark.parametrize(
    "other",
    [
        {},
        {"linear_targets": []},
        {"linear_targets": TARGETS},
        {"linear_targets": TARGETS[:2]},
        {"linear_targets": sorted(TARGETS)},
    ],
)
async def test_replay_compares_presence_order_and_duplicates(app: App, first, other):
    """No other list can replace a first submission, even from the same job."""
    await app.codex()
    _select(app)
    answer = await _ask(app, **first)
    assert answer.status_code == 200
    (saved,) = app.store.of(RefinementRound)
    assert saved.linear_targets == first.get("linear_targets")
    if not first:
        assert saved.linear_job_id == FIRST
        assert (saved.linear_credential_id, saved.linear_secret_ref) == (None, None)
    replay = await _ask(app, **other)
    if other == first:
        assert replay.json() == answer.json()
    else:
        assert _code(replay) == (409, "job_taken")


@pytest.mark.parametrize(
    "first", [{}, {"linear_targets": []}, {"linear_targets": TARGETS}]
)
async def test_revisions_cannot_resubmit_even_the_original_list(app: App, first):
    """The initial job alone can supply the field, including an empty list."""
    await app.codex()
    assert (await _ask(app, **first)).status_code == 200
    assert _code(
        await _ask(app, SECOND, linear_targets=first.get("linear_targets", []))
    ) == (409, "job_taken")


@pytest.mark.parametrize("other", [FIRST, SECOND])
async def test_competing_asks_compare_the_winning_snapshot(app: App, other):
    """A job inserted after the first look cannot replace the winning list."""
    await app.codex()
    assert (await _ask(app, linear_targets=TARGETS)).status_code == 200
    rows = app.store.rows
    app.store.rivals = [
        r
        for r in rows
        if isinstance(r, (RefinementRound, RefinementJob, RefinementJobRole))
    ]
    app.store.rows = [r for r in rows if r not in app.store.rivals]
    answer = await _ask(app, other, linear_targets=[] if other == FIRST else TARGETS)
    assert _code(answer) == (409, "job_taken")
    (saved,) = app.store.of(RefinementRound)
    assert (saved.linear_job_id, saved.linear_targets) == (FIRST, TARGETS)


@pytest.mark.parametrize(
    "state", ["none", "deleted", "revoked", "foreign", "other_slot", "wrong_provider"]
)
async def test_unavailable_key_does_not_block_lane_planning(app: App, state):
    """Other saved keys cannot replace a missing or unusable selection."""
    model = await app.codex()
    pick, key = _select(app)
    if state == "none":
        app.store.rows.remove(pick)
    elif state == "deleted":
        app.store.rows.remove(key)
        pick.credential_id = None
    elif state == "revoked":
        key.revoked_at = NOW
    elif state == "foreign":
        key.user_id = "other"
    elif state == "other_slot":
        pick.slot = "other"
    else:
        pick.credential_id = model.credential_id
    run = _run(1, lane="a")
    app.store.rows.append(run)
    fields = dict(
        lane="a",
        run={"lane": "a", "folder": run.folder},
        expected_repository={"repository_id": OLLAMA, "folder": ""},
        linear_targets=TARGETS,
    )
    answer = await _ask(app, **fields)
    assert answer.status_code == 200
    (saved,) = app.store.of(RefinementRound)
    assert saved.linear_targets == TARGETS
    assert (saved.linear_credential_id, saved.linear_secret_ref) == (None, None)
    fields["expected_repository"] = {"repository_id": OLLAMA, "folder": "other"}
    assert _code(await _ask(app, **fields)) == (409, "repository_changed")


@pytest.mark.parametrize(
    "changed",
    [
        {"linear_targets": None},
        {"linear_targets": [7]},
        {"linear_targets": [""]},
        {"roles": {}},
        {"roles": {"builder": CODEX}},
        {"roles": {"planner": CODEX, "builder": CODEX}},
        {"may_write": True},
        {"lane": "a"},
        {"run": {"lane": "a", "folder": "one"}},
        {"lane": "b", "run": {"lane": "a", "folder": "one"}},
    ],
)
async def test_only_initial_plan_shapes_can_supply_a_list(app: App, changed):
    """An empty list also requires the initial planner and matching run scope."""
    await app.codex()
    app.store.rows.append(_run(1, lane="a", folder="one"))
    assert (await _ask(app, **({"linear_targets": []} | changed))).status_code == 422
    assert not app.store.of(RefinementRound)


async def test_no_job_or_other_owner_can_submit_references(app: App):
    """A job identity cannot admit jobs and the service must name the workflow owner."""
    await app.codex()
    body = _asked(**PLANNING, linear_targets=TARGETS)
    assert (await app.call("", body, account=JOB)).status_code == 403
    assert _code(await _ask(app, user_id="other", linear_targets=TARGETS)) == (
        404,
        "workflow_missing",
    )
    assert not app.store.of(RefinementRound)


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"roles": {}},
        {"may_write": True},
        {"lane": "a"},
        {"lane": "b", "run": {"lane": "a", "folder": "one"}},
    ],
)
def test_old_wire_shapes_keep_the_field_absent(changes):
    """Round-tripping an old job must not add an empty list or require a new shape."""
    request = JobAdmission.model_validate(_asked(**(PLANNING | changes)))
    assert "linear_targets" not in request.model_dump(mode="json")


@pytest.mark.parametrize("ended", [False, True])
async def test_lane_plan_requires_its_own_ended_run(app: App, ended):
    """A matching lane string cannot substitute for an ended run of this workflow."""
    await app.codex()
    run = _run(1, lane="a", ended_at=NOW if ended else None)
    app.store.rows.append(run)
    answer = await _ask(
        app,
        lane="a",
        run={"lane": "a", "folder": "missing" if ended else run.folder},
        linear_targets=TARGETS,
    )
    assert _code(answer)[1] == ("run_missing" if ended else "run_not_ended")
    assert not app.store.of(RefinementRound)
