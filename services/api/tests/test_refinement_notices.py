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
from ge_api.routers import live
from ge_api.services.live_changes import LIVE_CHANNEL, RETIRE_PREFIX, readable_subjects
from ge_core.ports.identity import IdentityUnavailable, Principal, Role

ONE, TWO = "run-00000000000000a1", "run-00000000000000b2"
ABOUT = f"refinement:{WORKFLOW}"
ALL = {ABOUT, f"{ABOUT}:{ONE}", f"{ABOUT}:{TWO}", f"refinement_evals:{OWNER}"}
READER_CARDS = f"refinement_cards:{READER.user_id}"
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
    assert sorted(store.told) == sorted(ALL | {_card_notice(OWNER)})
    store.told.clear()
    only = {"user_id": OWNER, "workflow_id": str(WORKFLOW)}
    assert (await call("/notices", only)).status_code == 204
    assert store.told == [ABOUT, _card_notice(OWNER)]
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
    assert sorted(store.told) == sorted(ALL | {_card_notice(OWNER)})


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
    assert store.told == [ABOUT, f"{ABOUT}:{ONE}", _card_notice(OWNER)]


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


def _card_notice(viewer: str, workflow=WORKFLOW) -> str:
    """The internal candidate payload a workflow sends to a reader."""
    return f"__live_refinement_cards__:{json.dumps([viewer, str(workflow)])}"


def _card_stream(monkeypatch, store: Store) -> Stream:
    """Read the real folder access predicate over the fixture grant rows."""
    stream = Stream(monkeypatch)

    @asynccontextmanager
    async def stored() -> AsyncIterator[Store]:
        """Supply the same access rows to stream admission and delivery."""
        yield store

    stream.request.app.state.sessionmaker = stored
    return stream


async def test_workflow_notice_names_only_candidate_recipients(store, call):
    """A workflow write queues a card candidate for its owner and current sharee."""
    _shared_with_reader(store)
    assert (await call("/notices", EVERYTHING)).status_code == 204
    assert set(store.told) == ALL | {_card_notice(OWNER), _card_notice(READER.user_id)}


async def test_the_card_subscription_names_the_account_alone(store):
    """An account can ask for its card list, with no internal workflow candidate."""
    heard = await readable_subjects(
        store,
        READER,
        [READER_CARDS, f"refinement_cards:{OWNER}", _card_notice(READER.user_id)],
    )
    assert heard == {READER_CARDS}


@pytest.mark.parametrize(
    "grant", ["owner", "shared", "revoked", "operator", "other", "inactive", "bare"]
)
async def test_card_notice_checks_the_current_access_before_retiring(
    monkeypatch, store, grant
):
    """A retiring stream finishes access checks before it sends a card wake."""
    share = _shared_with_reader(store)
    stream = _card_stream(monkeypatch, store)
    viewer = OWNER if grant == "owner" else READER.user_id
    role = Role.DEV if grant == "operator" else Role.CONTRIBUTOR
    stream.account = Principal(user_id=viewer, role=role)
    subject = f"refinement_cards:{viewer}"
    response = await live.stream_changes(
        stream.request, stream.account, s=[subject], drain=True
    )
    frames = aiter(response.body_iterator)
    try:
        stream_id = (await frame(frames)).strip().splitlines()[1].removeprefix("data: ")
        assert await frame(frames) == f'event: ready\ndata: ["{subject}"]\n\n'
        recipient = STRANGER if grant == "other" else viewer
        payload = subject if grant == "bare" else _card_notice(recipient)
        stream.wakes.receive(None, 0, LIVE_CHANNEL, payload)
        if grant == "revoked":
            store.rows.remove(share)
        if grant == "inactive":
            stream.account = None
        retire = RETIRE_PREFIX + json.dumps([viewer, stream_id])
        stream.wakes.receive(None, 0, LIVE_CHANNEL, retire)
        if grant in {"owner", "shared"}:
            assert await frame(frames) == f'data: ["{subject}"]\n\n'
        assert await frame(frames) == "event: end\ndata: {}\n\n"
    finally:
        await frames.aclose()


async def test_a_candidate_arriving_during_identity_retry_uses_its_own_access_check(
    monkeypatch, store
):
    """A later allowed workflow does not make an earlier revoked candidate pass."""
    share = _shared_with_reader(store)
    store.rows.append(
        TraceFolderShare(folder_id=SECOND_WORKFLOW, user_id=READER.user_id)
    )
    stream = _card_stream(monkeypatch, store)
    started, release = asyncio.Event(), asyncio.Event()
    checked: list[frozenset] = []
    readable = live.readable_trace_folders

    async def authenticate(_headers):
        """Pause the first attempt, then transiently refuse it."""
        if not started.is_set():
            started.set()
            await release.wait()
            raise IdentityUnavailable()
        return READER

    async def scoped(db, principal, ids, **options):
        """Record active candidates and run their real read rule."""
        checked.append(ids)
        return await readable(db, principal, ids, **options)

    stream.authenticate.side_effect = authenticate
    monkeypatch.setattr(live, "_AUTH_RETRY_SECONDS", 0)
    monkeypatch.setattr(live, "readable_trace_folders", scoped)
    frames = await stream.open(READER_CARDS)
    try:
        assert await frame(frames) == f'event: ready\ndata: ["{READER_CARDS}"]\n\n'
        stream.wakes.receive(None, 0, LIVE_CHANNEL, _card_notice(READER.user_id))
        waiting = asyncio.create_task(frame(frames))
        await asyncio.wait_for(started.wait(), 0.5)
        store.rows.remove(share)
        stream.wakes.receive(
            None, 0, LIVE_CHANNEL, _card_notice(READER.user_id, SECOND_WORKFLOW)
        )
        release.set()
        assert await waiting == f'data: ["{READER_CARDS}"]\n\n'
        assert checked == [frozenset({WORKFLOW}), frozenset({SECOND_WORKFLOW})]
        assert stream.authenticate.await_count == 3
    finally:
        await frames.aclose()


async def test_a_card_wake_behind_another_frame_is_rechecked_before_drain(
    monkeypatch, store
):
    """An approved candidate held by the batch can lose its grant before delivery."""
    share = _shared_with_reader(store)
    stream = _card_stream(monkeypatch, store)
    auth_started, finish_auth = asyncio.Event(), asyncio.Event()
    batch_started, finish_batch = asyncio.Event(), asyncio.Event()
    read_checked = asyncio.Event()
    visibility = f"trace_folders:{READER.user_id}"
    readable = live.readable_trace_folders
    sleep = asyncio.sleep

    async def authenticate(_headers):
        """Hold authentication while a second subject starts a frame."""
        auth_started.set()
        await finish_auth.wait()
        return READER

    async def scoped(db, principal, ids, **options):
        """Signal when the current permission was read."""
        found = await readable(db, principal, ids, **options)
        read_checked.set()
        return found

    async def hold(delay):
        """Let the test end the frame's hold after access changes."""
        if delay == 1:
            batch_started.set()
            await finish_batch.wait()
        else:
            await sleep(delay)

    stream.authenticate.side_effect = authenticate
    monkeypatch.setattr(live, "BATCH_SECONDS", 1)
    monkeypatch.setattr(live, "readable_trace_folders", scoped)
    monkeypatch.setattr(live.asyncio, "sleep", hold)
    response = await live.stream_changes(
        stream.request, READER, s=[READER_CARDS, visibility], drain=True
    )
    frames = aiter(response.body_iterator)
    try:
        stream_id = (await frame(frames)).strip().splitlines()[1].removeprefix("data: ")
        assert (
            await frame(frames)
            == f'event: ready\ndata: ["{READER_CARDS}", "{visibility}"]\n\n'
        )
        stream.wakes.receive(None, 0, LIVE_CHANNEL, _card_notice(READER.user_id))
        waiting = asyncio.create_task(frame(frames))
        await asyncio.wait_for(auth_started.wait(), 0.5)
        stream.wakes.notify(visibility)
        assert await waiting == f'data: ["{visibility}"]\n\n'
        waiting = asyncio.create_task(frame(frames))
        await asyncio.wait_for(batch_started.wait(), 0.5)
        finish_auth.set()
        await asyncio.wait_for(read_checked.wait(), 0.5)
        stream.wakes.wake_all()
        assert await waiting == "event: heartbeat\ndata: {}\n\n"
        store.rows.remove(share)
        stream.wakes.receive(
            None,
            0,
            LIVE_CHANNEL,
            RETIRE_PREFIX + json.dumps([READER.user_id, stream_id]),
        )
        finish_batch.set()
        assert await frame(frames) == "event: end\ndata: {}\n\n"
        assert stream.authenticate.await_count == 2
    finally:
        await frames.aclose()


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
    card_subject = f"refinement_cards:{stream.account.user_id}"
    subjects = [ABOUT, models, card_subject]
    frames = await stream.open(*subjects)
    try:
        expected = json.dumps(sorted(subjects if is_owner else [ABOUT, card_subject]))
        assert await frame(frames) == f"event: ready\ndata: {expected}\n\n"
        payload = f"__live_refinement_models__:{json.dumps([ABOUT, models])}"
        stream.wakes.receive(None, 0, "ge_live_changes", payload)
        stream.wakes.receive(
            None, 0, LIVE_CHANNEL, _card_notice(stream.account.user_id)
        )
        assert await frame(frames) == f"data: {expected}\n\n"
    finally:
        await frames.aclose()
