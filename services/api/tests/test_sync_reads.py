"""Zero's permission endpoint answers from the application's read policies and writes
nothing."""

import asyncio
import json
import logging
from dataclasses import replace
from uuid import UUID, uuid4

import jwt
import pytest
import sqlalchemy as sa
from campaign_cells_support import _campaign
from custom_benchmark_rounds_api_support import OWNER as CB_OWNER
from custom_benchmark_rounds_api_support import STRANGER as CB_STRANGER
from custom_benchmark_rounds_api_support import _benchmark as _custom_benchmark
from pydantic import SecretStr
from run_groups_api_support import USER, _benchmark, _request

from ge_api.db.tables import AnalyzeDatasetStats, Campaign, RunGroup, Task, User
from ge_api.services import analyze_stats
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import (
    READ_KINDS,
    TOKEN_AUDIENCE,
    TOKEN_ISSUER,
    DatasetPageSelection,
    GroupListSelection,
    ReadKind,
    SyncResource,
    readable_group_lists,
    readable_pages,
    readable_resources,
)
from ge_api.settings import ApiSettings
from ge_api.testing import (
    as_user,
    drain_score_queue,
    statement_log,
    worker_sessions,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

KEY = "sync-read-test-key-that-is-at-least-32-bytes"


@pytest.fixture
async def sync_enabled(api_app, session):
    """Enable dedicated replica tokens with live database identity resolution."""
    api_app.state.api_settings = ApiSettings(
        zero_enabled=True, zero_signing_secret=SecretStr(KEY)
    )
    original = api_app.state.services.identity

    class LiveIdentity:
        """Use fixture authentication but re-resolve background callers from SQL."""

        async def authenticate(self, headers):
            """Preserve ordinary test request identities."""
            return await original.authenticate(headers)

        async def principal_for(self, user_id):
            """Read changed roles and account tombstones in the current transaction."""
            return await DatabasePrincipalRepository.read_principal(session, user_id)

    api_app.state.services = replace(api_app.state.services, identity=LiveIdentity())


async def _token(client, user_id="dev-contributor"):
    """Mint the same dedicated token the browser receives."""
    response = await client.post("/sync/token", headers=as_user(user_id))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["token"]


async def test_zero_disabled_by_default(client, users):
    """An unconfigured deployment exposes no replica credential."""
    response = await client.post("/sync/token", headers=as_user("dev-contributor"))
    assert response.status_code == 503


def test_an_api_key_is_refused_a_session_only_replica_token(monkeypatch):
    """The replica credential takes a browser session; a key cannot mint one."""
    from types import SimpleNamespace

    from fastapi import HTTPException
    from starlette.requests import Request

    from ge_api.deps import require_session

    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
    )
    monkeypatch.setattr("ge_api.deps.get_services", lambda request: services)
    request = Request(
        {
            "type": "http",
            "headers": [(b"authorization", b"Bearer ge-sk-not-a-session")],
        }
    )
    with pytest.raises(HTTPException) as refused:
        require_session(request, object())
    assert refused.value.status_code == 403


async def test_token_has_only_scoped_identity(client, users, sync_enabled):
    """No original token, role snapshot, or provider credentials enter Zero."""
    token = await _token(client)
    claims = jwt.decode(
        token, KEY, algorithms=["HS256"], audience=TOKEN_AUDIENCE, issuer=TOKEN_ISSUER
    )
    assert set(claims) == {"sub", "aud", "iss", "iat", "exp", "jti"}
    assert claims["exp"] - claims["iat"] == 300
    rejected = await client.get("/tasks", headers={"authorization": f"Bearer {token}"})
    assert rejected.status_code == 401


async def test_the_token_reply_names_the_list_generation_it_was_minted_under(
    client, session, users, sync_enabled
):
    """A benchmark the account comes to own raises the generation the next mint names,
    so a tab can tell a list newer than its token's."""
    stored = sa.select(User.permissions_generation).where(User.user_id == CB_OWNER)
    before = (await session.execute(stored)).scalar_one()
    first = await client.post("/sync/token", headers=as_user(CB_OWNER))

    await _custom_benchmark(session, 1)
    second = await client.post("/sync/token", headers=as_user(CB_OWNER))

    assert first.json()["permissions_generation"] == before
    assert first.json()["api_key_prefix"] == "ge-sk-"
    assert second.json()["permissions_generation"] == before + 1


async def test_the_answer_follows_privacy_and_role_changes_with_nothing_stored(
    client, session, users, sync_enabled
):
    """A role change takes a private task out of the next answer, and the endpoint
    keeps no grant, counter or document anywhere."""
    task = Task(
        org="sync-test",
        name="private",
        version=1,
        digest="sha256:" + "d" * 64,
        contributor_id="dev-contributor",
        title="Private",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(task)
    await session.flush()
    token = await _token(client, "dev-admin")
    headers = {"authorization": f"Bearer {token}"}
    request = {
        "resources": [
            {"kind": "task", "id": str(task.task_id)},
            {"kind": "task", "id": str(uuid4())},
        ]
    }
    response = await client.post("/sync/authorize", headers=headers, json=request)
    assert response.status_code == 200, response.text
    assert response.json()["allowed"] == [request["resources"][0]]
    assert set(response.json()) == {"user_id", "allowed", "pages"}
    await session.execute(
        sa.update(User).where(User.user_id == "dev-admin").values(role="contributor")
    )
    response = await client.post("/sync/authorize", headers=headers, json=request)
    assert response.json()["allowed"] == []
    tables = set(
        await session.scalars(
            sa.text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            )
        )
    )
    assert not tables & {
        "sync_read_grants",
        "sync_authorization_epoch",
        "comparison_reads",
        "comparison_source_versions",
    }


async def test_empty_revalidation_checks_live_account(
    client, session, users, sync_enabled
):
    """Empty query retransforms still reject a deactivated account."""
    token = await _token(client)
    headers = {"authorization": f"Bearer {token}"}
    response = await client.post(
        "/sync/authorize", headers=headers, json={"resources": []}
    )
    assert response.status_code == 200
    await session.execute(
        sa.update(User).where(User.user_id == "dev-contributor").values(is_active=False)
    )
    response = await client.post(
        "/sync/authorize", headers=headers, json={"resources": []}
    )
    assert response.status_code == 401


async def test_an_authorize_request_line_names_its_user(
    client, users, sync_enabled, caplog
):
    """Zero's authorize call logs the account its token names, as a session does."""
    token = await _token(client)
    caplog.clear()
    caplog.set_level(logging.INFO, logger="uvicorn.error.ge_api.performance")
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"resources": []},
    )
    assert response.status_code == 200, response.text
    [record] = [
        r for r in caplog.records if r.name == "uvicorn.error.ge_api.performance"
    ]
    line = json.loads(record.message.removeprefix("api_request "))
    assert (line["route"], line["user"]) == ("/sync/authorize", "dev-contributor")


async def test_bad_expired_and_wrong_audience_tokens_are_rejected(
    client, users, sync_enabled
):
    """Only valid, unexpired credentials scoped to Zero reach policy evaluation."""
    for changes in ({"exp": 1}, {"aud": "another-service"}, {"iss": "another-issuer"}):
        claims = {
            "sub": "dev-contributor",
            "aud": TOKEN_AUDIENCE,
            "iss": TOKEN_ISSUER,
            "iat": 1,
            "exp": 9999999999,
            "jti": "test",
            **changes,
        }
        token = jwt.encode(claims, KEY, algorithm="HS256")
        response = await client.post(
            "/sync/authorize",
            json={"resources": []},
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 401


async def test_permission_endpoint_writes_nothing_and_never_waits_on_a_writer(
    isolated_engine,
):
    """A transaction that changed an authorization source and stays open delays the
    answer by nothing, and the answer leaves no row behind."""
    async with isolated_engine.begin() as seed:
        await seed.execute(
            sa.insert(User).values(user_id="sync-writer", role="contributor")
        )
        await seed.execute(
            sa.insert(Task).values(
                org="sync-test",
                name="lock",
                version=1,
                digest="sha256:" + "e" * 64,
                contributor_id="sync-writer",
                title="Lock",
                domain="office",
                state=ReviewState.DRAFT,
                provenance=TaskProvenance.CONTRIBUTED,
                visibility=TaskVisibility.PRIVATE,
            )
        )
        task_id = await seed.scalar(sa.select(Task.task_id))
    principal = Principal(user_id="sync-writer", role=Role.CONTRIBUTOR)
    async with isolated_engine.begin() as writer:
        await writer.execute(
            sa.update(Task)
            .where(Task.task_id == task_id)
            .values(visibility=TaskVisibility.SHARED)
        )
        await writer.execute(
            sa.update(User).where(User.user_id == "sync-writer").values(role="admin")
        )
        async with isolated_engine.connect() as reader:
            from sqlalchemy.ext.asyncio import AsyncSession

            async with AsyncSession(bind=reader) as session:
                allowed = await asyncio.wait_for(
                    readable_resources(
                        session,
                        principal,
                        [SyncResource(kind="task", id=task_id)],
                    ),
                    timeout=1,
                )
                assert [(r.kind, str(r.id)) for r in allowed] == [
                    ("task", str(task_id))
                ]
                assert not session.in_transaction() or not session.dirty


async def test_a_second_kind_is_one_registry_row(session, users):
    """A kind registered with a loader is decided and returned with no other edit."""
    wanted = uuid4()

    async def load(_session, _principal, ids):
        """Allow every id asked."""
        return {"task": set(ids)}

    row = ReadKind("task", ("task",), load)
    principal = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    allowed = await readable_resources(
        session, principal, [SyncResource(kind="task", id=wanted)], (row,)
    )
    assert [(r.kind, r.id) for r in allowed] == [("task", wanted)]
    assert {row.asked for row in READ_KINDS} >= {
        "task",
        "trial",
        "job",
        "run_group",
        "analysis",
        "campaign",
    }


async def test_any_viewer_is_granted_a_campaign_and_an_unknown_id_is_not(
    client, session, users, fake_catalogs
):
    """A public campaign is everyone's, and the decision writes nothing."""
    started, _ = await _campaign(client, session, fake_catalogs)
    known = UUID(started["campaign_id"])
    viewer = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Keep each statement the decision runs."""
        statements.append(statement)

    engine = (await session.connection()).engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    allowed = await readable_resources(
        session,
        viewer,
        [
            SyncResource(kind="campaign", id=known),
            SyncResource(kind="campaign", id=uuid4()),
        ],
    )
    sa.event.remove(engine, "before_cursor_execute", record)

    assert [(r.kind, r.id) for r in allowed] == [("campaign", known)]
    assert statements
    assert all(s.lstrip().upper().startswith("SELECT") for s in statements)


@pytest.mark.parametrize("hidden", ["unpublished", "starting"])
async def test_a_campaign_that_is_not_public_is_refused(
    client, session, users, fake_catalogs, hidden
):
    """A benchmark gone private or a start that never finished reaches nobody."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    if hidden == "starting":
        change = sa.update(Campaign).where(Campaign.campaign_id == campaign_id)
        await session.execute(change.values(status="starting"))
    else:
        change = sa.update(Task).where(Task.task_id == jobs[0].task_id)
        await session.execute(change.values(visibility=TaskVisibility.PRIVATE))
    await session.commit()
    viewer = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)

    allowed = await readable_resources(
        session, viewer, [SyncResource(kind="campaign", id=campaign_id)]
    )

    assert allowed == []


async def test_a_group_list_answers_the_ids_the_rest_list_returns(
    client, session, users, sync_enabled
) -> None:
    """A source's list grant is `group_list_filters` itself: each viewer gets exactly
    the groups `GET /run-groups` lists them, an owner-only one for its submitter."""
    dataset_id, tasks = await _benchmark(session, count=1)
    launched = []
    for key in ("list-a", "list-b", "list-c"):
        created = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key=key),
            headers=as_user(USER),
        )
        assert created.status_code == 202, created.text
        launched.append(UUID(created.json()["group_id"]))
    (await session.get(RunGroup, launched[1])).owner_only = True
    (await session.get(RunGroup, launched[2])).submitted_by = "dev-dev"
    await session.commit()

    for viewer in (USER, "dev-dev", "dev-admin"):
        listed = await client.get(
            "/run-groups",
            params={"dataset_id": str(dataset_id)},
            headers=as_user(viewer),
        )
        assert listed.status_code == 200, listed.text
        token = await _token(client, viewer)
        answer = await client.post(
            "/sync/authorize",
            headers={"authorization": f"Bearer {token}"},
            json={"group_lists": [{"datasetId": str(dataset_id)}]},
        )
        assert answer.status_code == 200, answer.text
        allowed = answer.json()["allowed"]
        assert {a["kind"] for a in allowed} <= {"run_group_list"}
        expected = {g["group_id"] for g in listed.json()["items"]}
        assert {a["id"] for a in allowed} == expected, viewer
    # The admin, the last viewer, does not list another user's owner-only group.
    assert str(launched[1]) not in {a["id"] for a in allowed}


async def test_an_own_group_list_grants_only_the_viewers_own_groups(
    client, session, users, sync_enabled
) -> None:
    """An `own` selection grants the viewer's own groups of the source as
    `own_run_group_list`, not the other groups the plain list grants an admin."""
    dataset_id, tasks = await _benchmark(session, count=1)
    launched = []
    for key in ("own-a", "own-b"):
        created = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key=key),
            headers=as_user(USER),
        )
        assert created.status_code == 202, created.text
        launched.append(created.json()["group_id"])
    (await session.get(RunGroup, UUID(launched[1]))).submitted_by = "dev-admin"
    await session.commit()

    token = await _token(client, "dev-admin")
    answer = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={
            "group_lists": [
                {"datasetId": str(dataset_id), "own": True},
                {"datasetId": str(dataset_id)},
            ]
        },
    )

    assert answer.status_code == 200, answer.text
    allowed = {(a["kind"], a["id"]) for a in answer.json()["allowed"]}
    assert allowed == {
        ("own_run_group_list", launched[1]),
        ("run_group_list", launched[0]),
        ("run_group_list", launched[1]),
    }


async def test_many_group_list_sources_cost_one_read(client, session, users) -> None:
    """A direct call naming many sources, repeats included, reads them in one statement
    and grants exactly the groups the REST list rule gives each source."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="many"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    sources = (
        [GroupListSelection(dataset_id=dataset_id)] * 3
        + [GroupListSelection(dataset_id=uuid4()) for _ in range(20)]
        + [GroupListSelection(custom_benchmark_id=uuid4()) for _ in range(20)]
    )
    viewer = Principal(user_id=USER, role=Role.CONTRIBUTOR)
    with statement_log(session) as statements:
        allowed = await readable_group_lists(session, viewer, sources)
    reads = [s for s in statements if not s.lstrip().upper().startswith("SAVEPOINT")]
    assert len(reads) == 1, reads
    assert allowed == [
        SyncResource(kind="run_group_list", id=created.json()["group_id"])
    ]


async def test_a_direct_call_naming_more_sources_than_zero_can_is_refused(
    client, users, sync_enabled
) -> None:
    """Zero names at most 100 queries a request, so a call asking for 101 source lists
    came from no Zero client and is refused before any read."""
    token = await _token(client)
    answer = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"group_lists": [{"datasetId": str(uuid4())} for _ in range(101)]},
    )
    assert answer.status_code == 422, answer.text


async def test_a_runs_selection_is_answered_with_the_viewers_keys(
    client, session, users, sync_enabled
) -> None:
    """A runs selection returns the viewer's keys and the benchmark filter only to a
    viewer who reads that benchmark, and an ask naming no runs query reads none."""
    benchmark, _tasks = await _custom_benchmark(session, 1)
    await session.commit()
    named = {"run_lists": [{"customBenchmarkId": str(benchmark.benchmark_id)}]}
    answers = {}
    for viewer in (CB_OWNER, CB_STRANGER):
        token = await _token(client, viewer)
        answers[viewer] = await client.post(
            "/sync/authorize",
            headers={"authorization": f"Bearer {token}"},
            json=named,
        )
        assert answers[viewer].status_code == 200, answers[viewer].text
    owner, stranger = (answers[v].json() for v in (CB_OWNER, CB_STRANGER))
    assert {"audience:public", f"user:{CB_OWNER}"} <= set(owner["run_keys"])
    assert f"bench_owner:{benchmark.benchmark_id}" in owner["run_keys"]
    assert f"bench:{benchmark.benchmark_id}" not in stranger["run_keys"]
    filtered = {"kind": "run_benchmark_filter", "id": str(benchmark.benchmark_id)}
    assert filtered in owner["allowed"]
    assert filtered not in stranger["allowed"]
    token = await _token(client, CB_OWNER)
    bare = await client.post(
        "/sync/authorize", headers={"authorization": f"Bearer {token}"}, json={}
    )
    assert "run_keys" not in bare.json()


async def test_a_runs_ask_sets_no_count_of_its_own(client, users, sync_enabled) -> None:
    """Runs selections carry no bound here, so 101 are answered like one."""
    token = await _token(client)
    answer = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"run_lists": [{} for _ in range(101)]},
    )
    assert answer.status_code == 200, answer.text
    assert "run_keys" in answer.json()


async def test_a_group_list_names_exactly_one_source(
    client, users, sync_enabled
) -> None:
    """A selection with both sources, or neither, is refused like the REST list."""
    token = await _token(client)
    for selection in (
        {},
        {"datasetId": str(uuid4()), "customBenchmarkId": str(uuid4())},
    ):
        answer = await client.post(
            "/sync/authorize",
            headers={"authorization": f"Bearer {token}"},
            json={"group_lists": [selection]},
        )
        assert answer.status_code == 422, answer.text


async def test_a_custom_dataset_groups_page_goes_to_its_creator_alone(
    client, session, users
) -> None:
    """A dataset page is granted as its REST read answers: the creator's custom group
    gets its stored page, and another viewer, to whom it is not found, gets none."""
    # These modules import this one's token helper, so they load here, not at the top.
    from dataset_groups_support import _create, _definition, _own_round
    from dataset_reads_api_support import CURATOR, READER
    from test_analyze_board_public import _dataset, _round

    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await _own_round(session, dataset, members, CURATOR)
    await drain_score_queue(session)
    definition = _definition(members)
    created = await _create(client, dataset, CURATOR, definition)
    assert created.status_code == 201, created.text
    # A save stores the board; the rebuild that follows a scored trial stores its page.
    await analyze_stats.rebuild_dataset(worker_sessions(session), dataset)
    group_id = UUID(definition["group_id"])
    page_id = await session.scalar(
        sa.select(AnalyzeDatasetStats.page_id).where(
            AnalyzeDatasetStats.dataset_id == dataset,
            AnalyzeDatasetStats.group_id == group_id,
        )
    )
    assert page_id is not None
    selection = DatasetPageSelection(dataset_id=dataset, group_id=group_id)
    board_id = await session.scalar(
        sa.select(AnalyzeDatasetStats.board_id).where(
            AnalyzeDatasetStats.dataset_id == dataset,
            AnalyzeDatasetStats.group_id == group_id,
        )
    )

    for viewer, role, expected in (
        (CURATOR, Role.ADMIN, [str(page_id)]),
        (READER, Role.CONTRIBUTOR, []),
    ):
        pages = await readable_pages(
            session, Principal(user_id=viewer, role=role), [selection]
        )
        assert [page["page_id"] for page in pages] == expected, viewer
        boards = await readable_pages(
            session,
            Principal(user_id=viewer, role=role),
            [selection.model_copy(update={"include_board": True})],
        )
        assert [page["board_id"] for page in boards] == (
            [str(board_id)] if expected else []
        )
        empty_partition = selection.model_copy(
            update={"partition_id": "", "include_board": True}
        )
        empty_boards = await readable_pages(
            session, Principal(user_id=viewer, role=role), [empty_partition]
        )
        assert [page["board_id"] for page in empty_boards] == (
            [str(board_id)] if expected else []
        )
