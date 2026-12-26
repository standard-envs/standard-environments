"""Who may say that a refinement changed, and whose open pages hear it (STA-1390)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from google_identity_support import JOB, SERVICE
from refinement_store_support import OWNER, Store
from test_benchmark_group_notices import READER, Stream, frame
from test_internal_refinement import (
    FIRST,
    KEY,
    OTHER_KEY,
    SECOND,
    SECOND_WORKFLOW,
    STRANGER,
    THEIRS,
    WORKFLOW,
    _asked,
    _code,
)
from test_internal_refinement import bucket as bucket  # noqa: F401 -- fixture
from test_internal_refinement import call as call  # noqa: F401 -- fixture
from test_internal_refinement import github as github  # noqa: F401 -- fixture
from test_internal_refinement import inactive as inactive  # noqa: F401 -- fixture
from test_internal_refinement import store as store  # noqa: F401 -- fixture

from ge_api.db.tables import RefinementRound, TraceFolderShare
from ge_api.services.live_changes import readable_subjects
from ge_core.ports.identity import Principal, Role

ONE, TWO = "run-00000000000000a1", "run-00000000000000b2"
ABOUT = f"refinement:{WORKFLOW}"
ALL = {ABOUT, f"{ABOUT}:{ONE}", f"{ABOUT}:{TWO}", f"refinement_evals:{OWNER}"}
OF_JOB = f"/jobs/{FIRST}/notices"
#: Fits both routes; a job's own workflow and person come from its admission.
EVERYTHING = {
    "user_id": OWNER,
    "workflow_id": str(WORKFLOW),
    "rounds": [ONE, TWO],
    "evals": True,
}


async def test_the_service_names_a_workflow_its_rounds_and_the_owners_evals(
    store, call
):
    """Each part goes out under its own subject, and nothing that was not named."""
    assert (await call("/notices", EVERYTHING)).status_code == 204
    assert sorted(store.told) == sorted(ALL)
    store.told.clear()
    only = {"user_id": OWNER, "workflow_id": str(WORKFLOW)}
    assert (await call("/notices", only)).status_code == 204
    assert store.told == [ABOUT]
    store.told.clear()
    assert (
        await call("/notices", {"user_id": OWNER, "evals": True})
    ).status_code == 204
    assert store.told == [f"refinement_evals:{OWNER}"]


@pytest.mark.parametrize(
    "changed", [{"workflow_id": str(THEIRS)}, {"user_id": STRANGER}]
)
async def test_the_service_names_no_workflow_of_another_person(store, call, changed):
    """The person and the workflow must belong together, or nobody is told."""
    assert _code(await call("/notices", EVERYTHING | changed)) == (
        404,
        "workflow_missing",
    )
    assert store.told == []


async def test_a_job_tells_only_of_what_it_was_admitted_for(store, call):
    """An agent's machine sends this, so whose pages hear it is never its choice."""
    await call("/jobs", _asked())
    elsewhere = EVERYTHING | {"user_id": STRANGER, "workflow_id": str(THEIRS)}
    told = await call(OF_JOB, elsewhere, account=JOB, key=KEY)
    assert told.status_code == 204
    assert sorted(store.told) == sorted(ALL)


@pytest.mark.parametrize(
    ("path", "sender", "status"),
    [
        ("/notices", {"account": JOB, "key": KEY}, 403),
        ("/notices", {"account": "other@project.iam.gserviceaccount.com"}, 401),
        ("/notices", {"account": SERVICE, "aud": "https://other.example"}, 401),
        (OF_JOB, {"account": JOB, "key": OTHER_KEY}, 404),
        (OF_JOB, {"account": JOB}, 404),
        (f"/jobs/{SECOND}/notices", {"account": JOB, "key": KEY}, 404),
        (OF_JOB, {"account": JOB, "key": KEY, "aud": "https://other.example"}, 401),
    ],
)
async def test_a_refused_caller_tells_nobody(store, call, path, sender, status):
    """The two routes have the same door as the ones that hand out tokens."""
    await call("/jobs", _asked())
    refused = await call(path, EVERYTHING, **sender)
    assert refused.status_code == status
    if status == 404:
        assert refused.json() == {"detail": "no such job"}
    assert store.told == []


async def test_an_ended_job_tells_nobody(store, call):
    """A copied key is worth nothing here either once the job has ended."""
    await call("/jobs", _asked())
    await call(f"/jobs/{FIRST}/finish", account=JOB, key=KEY)
    refused = await call(OF_JOB, EVERYTHING, account=JOB, key=KEY)
    assert _code(refused) == (409, "job_ended")
    assert store.told == []


async def test_a_job_whose_workflow_was_deleted_still_tells_of_the_evals(store, call):
    """The workflow's pages are gone; the owner's evals are not."""
    await call("/jobs", _asked())
    (started,) = store.of(RefinementRound)
    started.workflow_id = None  # what the foreign key does
    rounds = await call(OF_JOB, {"rounds": [ONE]}, account=JOB, key=KEY)
    assert _code(rounds) == (409, "workflow_deleted")
    assert store.told == []
    assert (await call(OF_JOB, EVERYTHING, account=JOB, key=KEY)).status_code == 204
    assert store.told == [f"refinement_evals:{OWNER}"]


async def test_a_field_this_version_does_not_know_is_ignored(store, call):
    """A job runs for hours on the version it started with, so either side is newer."""
    newer = {"rounds": [ONE], "lanes": ["nightly"]}
    await call("/jobs", _asked())
    told = await call(OF_JOB, newer, account=JOB, key=KEY)
    assert told.status_code == 204
    assert store.told == [ABOUT, f"{ABOUT}:{ONE}"]


@pytest.mark.parametrize("name", ["", f"{ONE}:x", "run a", "run-\x00"])
async def test_a_round_is_named_by_its_id_alone(store, call, name):
    """A colon would name another part, and Postgres stores no NUL."""
    refused = await call("/notices", EVERYTHING | {"rounds": [ONE, name]})
    assert refused.status_code == 422
    assert store.told == []


async def test_the_service_names_no_round_without_its_workflow(store, call):
    """A 204 would say the round's page heard it, when nobody could."""
    lost = {"user_id": OWNER, "rounds": [ONE], "evals": True}
    assert (await call("/notices", lost)).status_code == 422
    assert store.told == []


def _shared_with_reader(store: Store) -> TraceFolderShare:
    """The owner's first workflow, shared with READER."""
    share = TraceFolderShare(folder_id=WORKFLOW, user_id=READER.user_id)
    store.rows.append(share)
    return share


@pytest.mark.parametrize(
    ("viewer", "role", "reads"),
    [
        (OWNER, Role.CONTRIBUTOR, True),
        (READER.user_id, Role.CONTRIBUTOR, True),
        (STRANGER, Role.CONTRIBUTOR, False),
        (READER.user_id, Role.ADMIN, False),
    ],
)
async def test_a_workflows_readers_hear_it_and_its_rounds(store, viewer, role, reads):
    """The rule is the workflow page's own, run over the stored rows; a round is as
    readable as its workflow, and evals are their owner's alone."""
    _shared_with_reader(store)
    heard = await readable_subjects(
        store,
        Principal(user_id=viewer, role=role),
        [
            *sorted(ALL),
            f"refinement:{SECOND_WORKFLOW}:{ONE}",
            f"refinement:{ONE}",
            f"refinement:{ONE}:{WORKFLOW}",
            "refinement",
            "refinement_evals",
            f"refinement_models:{OWNER}",
        ],
    )
    wanted = {ABOUT, f"{ABOUT}:{ONE}", f"{ABOUT}:{TWO}"} if reads else set()
    if viewer == OWNER:
        wanted |= {
            f"refinement:{SECOND_WORKFLOW}:{ONE}",
            f"refinement_evals:{OWNER}",
            f"refinement_models:{OWNER}",
        }
    assert heard == wanted


@pytest.mark.parametrize("subject", [ABOUT, f"{ABOUT}:{ONE}"])
async def test_a_reader_hears_nothing_once_sharing_ends(monkeypatch, store, subject):
    """The page is still open, so access is asked again at each delivery."""
    share = _shared_with_reader(store)
    stream = Stream(monkeypatch)

    @asynccontextmanager
    async def stored() -> AsyncIterator[Store]:
        """The stream's own look at the stored rows."""
        yield store

    stream.request.app.state.sessionmaker = stored
    frames = await stream.open(subject)
    assert await frame(frames) == f'event: ready\ndata: ["{subject}"]\n\n'
    stream.wakes.notify(subject)
    assert await frame(frames) == f'data: ["{subject}"]\n\n'
    store.rows.remove(share)
    stream.wakes.notify(subject)
    waiting = asyncio.create_task(anext(frames))
    done, _ = await asyncio.wait({waiting}, timeout=0.05)
    assert not done
    stream.wakes.wake_all()
    assert await asyncio.wait_for(waiting, 0.5) == "event: heartbeat\ndata: {}\n\n"
    await frames.aclose()


async def test_two_rounds_of_one_workflow_are_told_apart(store):
    """A page on one round does not read again for the other."""
    _shared_with_reader(store)
    heard = await readable_subjects(store, READER, [f"{ABOUT}:{ONE}"])
    assert heard == {f"{ABOUT}:{ONE}"}


@pytest.mark.parametrize("is_owner", [True, False], ids=["owner", "shared reader"])
async def test_model_save_delivers_only_admitted_subjects_in_one_frame(
    monkeypatch: pytest.MonkeyPatch, store: Store, is_owner: bool
) -> None:
    """Break: a catalog notice reaches a sharee or makes the owner read twice."""
    _shared_with_reader(store)
    stream = Stream(monkeypatch)
    if is_owner:
        stream.account = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)

    @asynccontextmanager
    async def stored() -> AsyncIterator[Store]:
        """Supply the workflow's real access rows to both admission and delivery."""
        yield store

    stream.request.app.state.sessionmaker = stored
    models = f"refinement_models:{OWNER}"
    subjects = [ABOUT, models]
    frames = await stream.open(*subjects)
    try:
        expected = json.dumps(subjects if is_owner else [ABOUT])
        assert await frame(frames) == f"event: ready\ndata: {expected}\n\n"
        payload = f"__live_refinement_models__:{json.dumps(subjects)}"
        stream.wakes.receive(None, 0, "ge_live_changes", payload)
        assert await frame(frames) == f"data: {expected}\n\n"
    finally:
        await frames.aclose()
