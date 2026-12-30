"""Which refinement jobs the app admits, and which GitHub token each caller gets."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from credential_vault_support import stored_key
from fastapi import FastAPI
from google_identity_support import JOB, SERVICE, settings, token, trust_google_key
from refinement_store_support import (
    MINT,
    NOW,
    OWNER,
    PULLS_TOKEN,
    READ_TOKEN,
    Accounting,
    GitHub,
    Store,
    connected_source,
)
from repo_sources_api_support import (
    INSTALLATION,
    OLLAMA,
    PERMISSION,
    TREE,
    TREE_ROUTE,
    recorded,
)
from sqlalchemy.dialects import postgresql

from ge_api import deps
from ge_api.db.base import Base
from ge_api.db.tables import (
    ComputeUsageAttempt,
    RefinementJob,
    RefinementRound,
    RepoSource,
    TraceFolder,
    UserPluginPick,
    WorkflowLaneRepository,
    WorkflowRepository,
)
from ge_api.routers import internal_refinement
from ge_api.services import refinement_collected, refinement_jobs
from ge_api.services.compute_accounting import compute_accounting_scope
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.launch_admission import admission_scope
from ge_api.services.refinement_jobs import JOB_ACCESS
from ge_core.gcp_batch.objects import FolderToken
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused

WORKFLOW, SECOND_WORKFLOW, THEIRS, SOURCE, OTHER_SOURCE = (
    UUID(int=n) for n in range(1, 6)
)
ROUND, NEXT_ROUND, FIRST, SECOND = (UUID(int=n) for n in range(11, 15))
ORGANIZATION = UUID(int=21)
STRANGER = "stranger"
KEY, OTHER_KEY = "first-job-key", "second-job-key"
HEAD = recorded("commit_head")["sha"]
LATER = "f" * 40
ACCOUNTING = Accounting()
NEWEST = "GET /repos/davidbzyk/Ollama/commits/main"


def _sha256(key: str) -> str:
    """What the service sends in a key's place."""
    return hashlib.sha256(key.encode()).hexdigest()


def _asked(**changed: Any) -> dict[str, Any]:
    """What the service sends to admit the first job, *changed*."""
    return {
        "job_id": str(FIRST),
        "round_id": str(ROUND),
        "user_id": OWNER,
        "workflow_id": str(WORKFLOW),
        "machine_type": "n2-standard-4",
        "batch_job": f"refinement-{changed.get('job_id', FIRST)}",
        "region": "us-east1",
        "disk_gib": 100,
        "external_ip": True,
        "may_write": True,
        "key_sha256": _sha256(KEY),
        "lane": "",
        "roles": {},
    } | changed


@pytest.fixture
def store() -> Store:
    """An owner's two workflows, the first linked to a repository, and a stranger's."""
    return Store(
        TraceFolder(folder_id=WORKFLOW, owner_id=OWNER, name="a", created_at=NOW),
        TraceFolder(
            folder_id=SECOND_WORKFLOW, owner_id=OWNER, name="b", created_at=NOW
        ),
        TraceFolder(folder_id=THEIRS, owner_id=STRANGER, name="c", created_at=NOW),
        connected_source(SOURCE, OLLAMA),
        connected_source(OTHER_SOURCE, 5),
        WorkflowRepository(
            workflow_id=WORKFLOW, source_id=SOURCE, folder="", linked_at=NOW
        ),
    )


@pytest.fixture
def github() -> GitHub:
    """GitHub as recorded."""
    return GitHub()


def _left(app: Any) -> Any:
    """*app* under a server that says, as uvicorn does, that the caller is gone."""

    async def served(scope: Any, receive: Any, send: Any) -> None:
        """Pass the whole request on, then only the hang-up."""
        whole = False

        async def heard() -> Any:
            """The request's next part, or that nobody waits for the answer."""
            nonlocal whole
            if whole:
                return {"type": "http.disconnect"}
            part = await receive()
            whole = not part.get("more_body", False)
            return part

        await app(scope, heard, send)

    return served


Call = Callable[..., Any]


@pytest.fixture
def inactive(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The accounts that may no longer sign in; a test adds to it."""
    gone: set[str] = set()

    async def account(session: Store, user_id: str) -> Principal | None:
        """The account as this request first read it; None for one that is gone."""
        now = None if user_id in gone else Principal(user_id=user_id, role=Role.ADMIN)
        return session.loaded.setdefault((Principal, user_id), now)

    monkeypatch.setattr(DatabasePrincipalRepository, "read_principal", account)
    return gone


class Bucket:
    """The bucket of runs' steps: each folder it lent, and what happens meanwhile."""

    def __init__(self) -> None:
        """Lend for an hour."""
        self.lent: list[str] = []
        self.on_disk = False
        self.meanwhile: Callable[[], Any] = lambda: None

    async def lend(self, folder: str) -> FolderToken | None:
        """A token of its own for each ask, or None when the app keeps its own files."""
        if self.on_disk:
            return None
        self.lent.append(folder)
        self.meanwhile()
        token = f"ya29.lent-{len(self.lent)}"
        return FolderToken("runs-bucket", folder, token, NOW + timedelta(hours=1))


@pytest.fixture
def bucket() -> Bucket:
    """A bucket that lends its folders."""
    return Bucket()


@pytest.fixture
def call(
    monkeypatch: pytest.MonkeyPatch,
    store: Store,
    github: GitHub,
    inactive: set[str],
    bucket: Bucket,
) -> Call:
    """Send one request as the service, or as a job with *key*."""
    trust_google_key(monkeypatch)

    async def balance(_session: Any, **_who: Any) -> UUID:
        """An organization that can pay."""
        return ORGANIZATION

    async def send(
        path: str,
        body: dict[str, Any] | None = None,
        *,
        account: str = SERVICE,
        key: str | None = None,
        policy: Any = balance,
        accounting: Any = ACCOUNTING,
        leaves: bool = False,
        **claims: Any,
    ) -> httpx.Response:
        """The app's answer over the stored rows, which it has not read yet. A caller
        who *leaves* hangs up once the request is sent."""
        store.expire_all()
        app = FastAPI()
        app.include_router(internal_refinement.router)
        app.dependency_overrides[deps.get_session] = lambda: store
        app.dependency_overrides[deps.get_github_app] = github.app
        app.dependency_overrides[deps.get_workflow_trace_store] = lambda: bucket
        app.dependency_overrides[deps.get_api_config] = lambda: settings()
        for unused in (deps.get_services, deps.get_model_catalogs):
            app.dependency_overrides[unused] = lambda: None
        headers = {"authorization": f"Bearer {token(email=account, **claims)}"}
        if key is not None:
            headers["x-refinement-job-key"] = key
        with admission_scope(policy), compute_accounting_scope(accounting):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_left(app) if leaves else app),
                base_url="http://test",
            ) as client:
                return await client.post(
                    f"/internal/refinement{path}", json=body, headers=headers
                )

    return send


def _code(answer: httpx.Response) -> tuple[int, str]:
    """A refusal's status and code."""
    return answer.status_code, answer.json()["detail"]["code"]


async def test_an_ended_job_gets_no_token(store, github, call):
    """A copied key is worth nothing once the job ends, and GitHub is not asked."""
    assert (await call("/jobs", _asked())).status_code == 200
    ended = await call(f"/jobs/{FIRST}/finish", account=JOB, key=KEY)
    assert ended.status_code == 204
    github.asked.clear()
    for access in ("read", "write"):
        refused = await call(
            f"/jobs/{FIRST}/github-token", {"access": access}, account=JOB, key=KEY
        )
        assert _code(refused) == (409, "job_ended")
    assert _code(await call("/jobs", _asked())) == (409, "job_ended")
    assert github.asked == []


async def test_a_job_nobody_finished_loses_its_access_after_a_while(
    store, call, lane_link
):
    """Its machine's key would otherwise open the repository for ever."""
    assert (await call("/jobs", _asked(lane=lane_link.lane))).status_code == 200
    assert store.of(RefinementRound)[0].lane == "nightly"
    (job,) = store.of(RefinementJob)
    for age, status in ((JOB_ACCESS - timedelta(minutes=1), 200), (JOB_ACCESS, 409)):
        job.admitted_at = datetime.now(UTC) - age
        answer = await call(
            f"/jobs/{FIRST}/github-token", {"access": "read"}, account=JOB, key=KEY
        )
        assert answer.status_code == status
    assert _code(answer) == (409, "job_ended")


@pytest.mark.parametrize("key", [OTHER_KEY, "", None, _sha256(KEY)])
async def test_a_job_cannot_speak_for_another(store, github, call, key):
    """All jobs share one Google account, so only the key tells them apart; a wrong
    one reads like a job that does not exist."""
    await call("/jobs", _asked())
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    assert (await call("/jobs", second)).status_code == 200
    github.asked.clear()
    for job_id, sent in ((FIRST, key), (UUID(int=99), KEY)):
        for path, body in (("github-token", {"access": "write"}), ("finish", None)):
            refused = await call(f"/jobs/{job_id}/{path}", body, account=JOB, key=sent)
            assert (refused.status_code, refused.json()["detail"]) == (
                404,
                "no such job",
            )
    assert github.asked == []
    assert [job.ended_at for job in store.of(RefinementJob)] == [None, None]


async def test_only_the_service_admits_jobs_and_reads_with_no_job(store, github, call):
    """An agent's machine holds the job account, so it must not start work or read a
    repository it was not admitted for."""
    for path, body in (
        ("/jobs", _asked()),
        (f"/workflows/{WORKFLOW}/github-token", None),
        (f"/workflows/{WORKFLOW}/agent", None),
    ):
        assert (await call(path, body, account=JOB, key=KEY)).status_code == 403
    assert (store.of(RefinementJob), github.asked) == ([], [])


async def test_a_token_made_for_another_address_is_refused(store, call):
    """Google signs such a token for any service the account calls."""
    paths = {
        "/jobs": _asked(),
        f"/jobs/{FIRST}/github-token": {"access": "read"},
        f"/jobs/{FIRST}/finish": None,
        f"/workflows/{WORKFLOW}/github-token": None,
    }
    for path, body in paths.items():
        answer = await call(path, body, aud="https://other.example")
        assert answer.status_code == 401
    assert store.of(RefinementRound) == []


async def test_a_refused_launch_records_nothing(store, github, call):
    """No balance, no job: GitHub is not asked, and the amount stays out."""

    async def broke(_session: Any, **_who: Any) -> UUID:
        """The policy's refusal."""
        raise SpendRefused(
            CeilingDecision(allowed=False, estimated_usd=0.0, reason="add credit")
        )

    refused = await call("/jobs", _asked(), policy=broke)
    assert refused.status_code == 402
    assert refused.json()["detail"] == {
        "code": "balance_exhausted",
        "message": "add credit",
    }
    assert store.of(RefinementRound) + store.of(RefinementJob) == []
    assert github.asked == []


async def test_admitting_a_job_again_changes_nothing(store, github, call):
    """The service may ask twice after a lost answer; other details under the same id
    are refused, so a second key cannot take the job over."""
    first = await call("/jobs", _asked())
    assert first.json() == {
        "job_id": str(FIRST),
        "repository_id": OLLAMA,
        "repository": "davidbzyk/Ollama",
        "folder": "",
        "commit": HEAD,
    }
    assert (await call("/jobs", _asked())).json() == first.json()
    for changed in (
        {"key_sha256": _sha256(OTHER_KEY)},
        {"machine_type": "n2-standard-32"},
        {"batch_job": "refinement-plan-2"},
        {"region": "us-central1"},
        {"disk_gib": 200},
        {"external_ip": False},
        {"may_write": False},
        {"round_id": str(NEXT_ROUND)},
        {"workflow_id": str(SECOND_WORKFLOW)},
        {"user_id": STRANGER},
        {"lane": "nightly"},
        {"roles": {"writer": {"cli": "codex", "model": "gpt-6-luna"}}},
    ):
        refused = await call("/jobs", _asked(**changed))
        assert _code(refused) == (409, "job_taken"), changed
    (job,) = store.of(RefinementJob)
    assert (job.key_sha256, job.organization_id) == (_sha256(KEY), ORGANIZATION)
    assert job.may_write is True


async def test_admission_leaves_the_usage_books_alone(store, call):
    """The books are append-only: a line written now would keep the service's facts and
    their price. The worker writes it from what Google says of the job."""
    assert (await call("/jobs", _asked())).status_code == 200
    assert len(store.of(RefinementJob)) == 1
    assert store.of(ComputeUsageAttempt) == []


async def test_a_batch_job_belongs_to_one_job(store, call):
    """Two jobs on one usage line would be charged as one."""
    batch_job = _asked()["batch_job"]
    await call("/jobs", _asked())
    second = _asked(
        job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY), batch_job=batch_job
    )
    assert _code(await call("/jobs", second)) == (409, "job_taken")
    assert len(store.of(RefinementJob)) == 1


async def test_a_batch_job_on_anothers_usage_line_is_refused(store, call):
    """The end of this job would close that line and charge its owner."""
    theirs = {"attempt_id": UUID(int=31), "attempt_key": "another-launch"}
    store.rows.append(ComputeUsageAttempt(**theirs, user_id=STRANGER))
    refused = await call("/jobs", _asked(batch_job="another-launch"))
    assert _code(refused) == (409, "job_taken")
    (line,) = store.of(ComputeUsageAttempt)
    assert (line.attempt_id, line.user_id) == (theirs["attempt_id"], STRANGER)


async def test_one_ask_sent_twice_at_once_does_not_meet_its_own_line(store, call):
    """The other answer stored the round and the job a moment before, and the job's
    machine already runs."""
    first = await call("/jobs", _asked())
    line = ComputeUsageAttempt(
        attempt_id=UUID(int=32), attempt_key=_asked()["batch_job"]
    )
    store.rivals = [*store.of(RefinementRound), *store.of(RefinementJob), line]
    store.rows = [row for row in store.rows if row not in store.rivals]
    again = await call("/jobs", _asked())
    assert (again.status_code, again.json()) == (200, first.json())
    assert len(store.of(RefinementJob)) == 1


@pytest.mark.parametrize(
    "changed",
    [
        {"batch_job": ""},
        {"batch_job": "../jobs/another"},
        {"batch_job": "a" * 64},
        {"batch_job": "ends-with-"},
        {"batch_job": f"ge-{SECOND}-grader"},
        {"region": "us-east1/jobs/another"},
        {"disk_gib": 0},
    ],
)
async def test_a_machine_that_cannot_be_named_is_no_ask(store, call, changed):
    """The job's id and region go into the name Google is asked for, in the form Google
    takes. A trial's next phase has a name anyone can work out before it starts."""
    assert (await call("/jobs", _asked(**changed))).status_code == 422
    assert store.of(RefinementJob) == []


async def test_a_deleted_workflow_still_repeats_its_running_jobs_answer(store, call):
    """Deleting the workflow empties the round's link to it: a job already admitted gets
    the same answer again, and no new job starts."""
    first = await call("/jobs", _asked())
    store.rows.remove(await store.get(TraceFolder, WORKFLOW))
    (round_,) = store.of(RefinementRound)
    round_.workflow_id = None  # what the foreign key does
    again = await call("/jobs", _asked())
    assert (again.status_code, again.json()) == (200, first.json())
    stolen = await call("/jobs", _asked(key_sha256=_sha256(OTHER_KEY)))
    assert _code(stolen) == (409, "job_taken")
    second = await call("/jobs", _asked(job_id=str(SECOND)))
    assert _code(second) == (404, "workflow_missing")


async def test_a_workflow_is_admitted_for_its_owner_alone(store, github, call):
    """Another account's workflow reads as missing, before GitHub or the balance."""
    for changed in ({"workflow_id": str(THEIRS)}, {"user_id": STRANGER}):
        refused = await call("/jobs", _asked(**changed))
        assert _code(refused) == (404, "workflow_missing")
    assert (store.of(RefinementRound), github.asked) == ([], [])


async def test_a_round_keeps_its_first_commit_and_workflow(store, github, call):
    """Every job of a round works on one commit, though the branch has moved, and
    another workflow or lane cannot join it."""
    await call("/jobs", _asked())
    github.changed[NEWEST] = (200, {**recorded("commit_head"), "sha": LATER})
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    assert (await call("/jobs", second)).json()["commit"] == HEAD
    for changed in ({"workflow_id": str(SECOND_WORKFLOW)}, {"lane": "nightly"}):
        other = _asked(job_id=str(UUID(int=30)), **changed)
        assert _code(await call("/jobs", other)) == (409, "round_taken")
    later = _asked(job_id=str(UUID(int=31)), round_id=str(NEXT_ROUND))
    assert (await call("/jobs", later)).json()["commit"] == LATER


async def test_no_new_job_joins_a_round_whose_repository_was_disconnected(store, call):
    """It could never get a token, so it is refused before a machine starts; the job
    already admitted still gets its answer again."""
    first = await call("/jobs", _asked())
    (round_,) = store.of(RefinementRound)
    round_.source_id = None  # what the foreign key does
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    assert _code(await call("/jobs", second)) == (409, "disconnected")
    assert len(store.of(RefinementJob)) == 1
    assert (await call("/jobs", _asked())).json() == first.json()


@pytest.mark.parametrize(
    ("changed", "status", "told"),
    [
        (
            {PERMISSION: (200, recorded("collaborator_permission_none"))},
            403,
            {
                "code": "no-access",
                "message": "the owner no longer has access to davidbzyk/Ollama "
                "on GitHub",
            },
        ),
        (
            {MINT: (404, recorded("installation_not_found"))},
            409,
            {
                "code": "disconnected",
                "message": f"the GitHub App is no longer installed ({INSTALLATION})",
            },
        ),
        ({MINT: (500, {})}, 502, "GitHub did not answer"),
    ],
    ids=["access-lost", "app-uninstalled", "github-down"],
)
async def test_a_later_job_of_a_round_asks_github_like_the_first(
    store, github, call, changed, status, told
):
    """A job that could get no token never starts a machine, though our own row still
    says connected; the job already admitted repeats its answer and asks nobody."""
    first = await call("/jobs", _asked())
    before = [dict(vars(row)) for row in store.rows]
    github.changed = changed
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    refused = await call("/jobs", second)
    assert refused.status_code == status
    assert refused.json()["detail"] == told
    assert [dict(vars(row)) for row in store.rows] == before
    github.asked.clear()
    assert (await call("/jobs", _asked())).json() == first.json()
    assert github.asked == []


@pytest.mark.parametrize(
    ("column", "refusal"),
    [
        ("source_id", (409, "disconnected")),
        ("workflow_id", (404, "workflow_missing")),
        ("user_id", (403, "user_inactive")),
    ],
)
async def test_what_is_deleted_during_admission_is_named(store, call, column, refusal):
    """The owner may disconnect or delete while GitHub is asked; the service hears the
    same reason as a moment later."""
    store.broken = f"fk_refinement_rounds_{column}"
    assert _code(await call("/jobs", _asked())) == refusal
    assert store.of(RefinementRound) + store.of(RefinementJob) == []


@pytest.mark.parametrize("field", ["user_id", "machine_type"])
async def test_text_postgres_cannot_store_is_refused(store, github, call, field):
    """Postgres text holds no NUL character."""
    refused = await call("/jobs", _asked(**{field: "a\0b"}))
    assert refused.status_code == 422
    assert (store.of(RefinementJob), github.asked) == ([], [])


@pytest.mark.parametrize("left_out", ["may_write", "lane", "roles"])
async def test_a_job_must_say_what_it_may_do(store, call, left_out):
    """The service decides these for every job; one left out is a mistake, not a no."""
    asked = _asked()
    del asked[left_out]
    assert (await call("/jobs", asked)).status_code == 422
    assert store.of(RefinementJob) == []


async def test_a_job_admitted_to_read_never_gets_a_push_token(github, call):
    """A planner's machine works on text an agent wrote; it can ask, and gets no token
    that pushes, by its own key or through the service."""
    await call("/jobs", _asked(may_write=False))
    path = f"/jobs/{FIRST}/github-token"
    github.asked.clear()
    for who in ({"account": JOB, "key": KEY}, {}):
        refused = await call(path, {"access": "write"}, **who)
        assert _code(refused) == (403, "read_only")
    assert github.asked == []
    read = await call(path, {"access": "read"}, account=JOB, key=KEY)
    assert read.json()["token"] == READ_TOKEN
    # Only the workflow's token lists pull requests; no job's does.
    assert not any("pull_requests" in held for held in github.permissions)


async def test_a_deleted_workflow_ends_push_tokens_and_unlinking_does_not(
    store, github, call
):
    """A round's plan was approved for its repository, so unlinking changes the next
    round only; with the workflow deleted, a running job may still read."""
    await call("/jobs", _asked())
    path, ask = f"/jobs/{FIRST}/github-token", {"account": JOB, "key": KEY}
    store.rows.remove(store.of(WorkflowRepository)[0])
    assert (await call(path, {"access": "write"}, **ask)).status_code == 200
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    assert (await call("/jobs", second)).status_code == 200
    store.rows.remove(await store.get(TraceFolder, WORKFLOW))
    store.of(RefinementRound)[0].workflow_id = None  # what the foreign key does
    github.asked.clear()
    refused = await call(path, {"access": "write"}, **ask)
    assert _code(refused) == (409, "workflow_deleted")
    assert github.asked == []
    assert (await call(path, {"access": "read"}, **ask)).status_code == 200


def _rewrite(store: Store, entity: type[Base], **values: Any) -> None:
    """Commit new *values* to the first row of *entity*; a request that read the old row
    still holds that one."""
    old = store.of(entity)[0]
    kept = {c.key: getattr(old, c.key) for c in sa.inspect(entity).column_attrs}
    store.rows[store.rows.index(old)] = entity(**{**kept, **values})


def _suspended(_store: Store, inactive: set[str]) -> None:
    """An admin suspends the owner."""
    inactive.add(OWNER)


def _deleted(store: Store, _inactive: set[str]) -> None:
    """The owner deletes the workflow, and its keys do the rest."""
    store.rows = [
        row
        for row in store.rows
        if not isinstance(row, WorkflowRepository)
        and getattr(row, "folder_id", None) != WORKFLOW
    ]
    for round_ in store.of(RefinementRound):
        round_.workflow_id = None


def _closed(store: Store, _inactive: set[str]) -> None:
    """The same, as the app does it: the workflow's own rows are kept for a while."""
    _rewrite(store, TraceFolder, owner_id=None, former_owner_id=OWNER)
    for round_ in store.of(RefinementRound):
        round_.workflow_id = None


def _unlinked(store: Store, _inactive: set[str]) -> None:
    """The owner unlinks the workflow from its repository."""
    store.rows.remove(store.of(WorkflowRepository)[0])


def _disconnected(store: Store, inactive: set[str]) -> None:
    """The owner disconnects the repository, and its keys do the rest."""
    _unlinked(store, inactive)
    store.rows = [
        row
        for row in store.rows
        if not (isinstance(row, RepoSource) and row.source_id == SOURCE)
    ]
    for round_ in store.of(RefinementRound):
        round_.source_id = None


def _ended(store: Store, _inactive: set[str]) -> None:
    """The service ends the job."""
    store.of(RefinementJob)[0].ended_at = NOW


def _relinked(store: Store, _inactive: set[str]) -> None:
    """The owner links the workflow to another repository."""
    _rewrite(store, WorkflowRepository, source_id=OTHER_SOURCE)


def _other_folder(store: Store, _inactive: set[str]) -> None:
    """The owner links the workflow to another folder of the same repository."""
    _rewrite(store, WorkflowRepository, folder="environment")


def _relinked_and_disconnected(store: Store, inactive: set[str]) -> None:
    """The owner links the workflow elsewhere, then disconnects the first one."""
    _relinked(store, inactive)
    store.rows.remove(store.of(RepoSource)[0])


def _reinstalled(store: Store, _inactive: set[str]) -> None:
    """The owner connects the repository again, through another installation."""
    _rewrite(store, RepoSource, installation_id=INSTALLATION + 1)


def _reinstalled_under_the_reader(store: Store, _inactive: set[str]) -> None:
    """The same, in the row a request still holds: a session refreshes it in place."""
    store.of(RepoSource)[0].installation_id = INSTALLATION + 1


def _other_github_account(store: Store, _inactive: set[str]) -> None:
    """The owner connects the repository again as another GitHub user."""
    _rewrite(store, RepoSource, github_user_id=1)


def _another_repository(store: Store, _inactive: set[str]) -> None:
    """The connection names another repository; nothing in the app does this."""
    _rewrite(store, RepoSource, github_repo_id=5)


def _handed_over(store: Store, _inactive: set[str]) -> None:
    """The workflow has another owner; nothing in the app does this."""
    _rewrite(store, TraceFolder, owner_id=STRANGER)


def _only_reads(store: Store, _inactive: set[str]) -> None:
    """The job may no longer push; nothing in the app does this."""
    _rewrite(store, RefinementJob, may_write=False)


def _other_key(store: Store, _inactive: set[str]) -> None:
    """The job has another key; nothing in the app does this."""
    _rewrite(store, RefinementJob, key_sha256=_sha256(OTHER_KEY))


async def test_no_job_works_on_the_collected_sessions_not_even_an_admins(
    store, call, monkeypatch
):
    """They are other people's. The account that asks is an admin's here, and the row is
    as the admins' switch makes it."""
    monkeypatch.setattr(refinement_collected, "notify_refinement_sessions", AsyncMock())
    await refinement_collected.turn_collecting(store, on=True)
    (collected,) = [row for row in store.of(TraceFolder) if row.keeps_refinement]
    collected.folder_id = UUID(int=9)
    refused = await call("/jobs", _asked(workflow_id=str(collected.folder_id)))
    assert _code(refused) == (404, "workflow_missing")
    assert store.of(RefinementJob) == []


async def test_an_admission_holds_its_workflow_against_a_deletion() -> None:
    """FOR SHARE serializes with workflow and lane deletion (FOR NO KEY UPDATE)."""
    session = AsyncMock()
    await refinement_jobs._check_owned(session, WORKFLOW, OWNER)
    (read,) = session.scalar.await_args.args
    assert str(read.compile(dialect=postgresql.dialect())).endswith("FOR SHARE")


SECOND_JOB = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
JOB_TOKEN, FLOW_TOKEN = (
    f"/jobs/{FIRST}/github-token",
    f"/workflows/{WORKFLOW}/github-token",
)
READ, WRITE = {"access": "read"}, {"access": "write"}
EXPECTED_LINK = {"repository_id": OLLAMA, "folder": ""}


@pytest.fixture
def lane_link(store: Store) -> WorkflowLaneRepository:
    """A lane linked to Ollama while the workflow links to repository 5."""
    store.of(WorkflowRepository)[0].source_id = OTHER_SOURCE
    link = WorkflowLaneRepository(
        workflow_id=WORKFLOW, lane="nightly", source_id=SOURCE, folder="", linked_at=NOW
    )
    store.rows.append(link)
    return link


@pytest.mark.parametrize("lane", [None, " ", "a/b"])
async def test_internal_repository_routes_reject_invalid_lane(call, github, lane):
    """A malformed supplied scope cannot acquire the workflow's repository."""
    for path, body in ((FLOW_TOKEN, {}), ("/jobs", _asked())):
        assert (await call(path, body | {"lane": lane})).status_code == 422
    assert github.asked == []


@pytest.mark.parametrize(
    "bad_target", [{"repository_id": OLLAMA}, {"repository_id": True, "folder": ""}]
)
async def test_internal_repository_routes_reject_incomplete_or_boolean_target(
    call, github, bad_target
):
    """A caller's expectation must contain both an integer ID and a folder."""
    for path, body in ((FLOW_TOKEN, {}), ("/jobs", _asked())):
        answer = await call(path, body | {"expected_repository": bad_target})
        assert answer.status_code == 422
    assert github.asked == []


@pytest.mark.parametrize("path", [FLOW_TOKEN, "/jobs"])
async def test_new_rounds_and_read_tokens_inherit_the_workflow(
    store, github, call, path
):
    """A lane without an override checks the expectation against the workflow link."""
    body = {"lane": "weekly"} if path == FLOW_TOKEN else _asked(lane="weekly")
    default = store.of(WorkflowRepository)[0]
    store.rows.remove(default)
    assert _code(await call(path, body)) == (409, "no_repository")
    store.rows.append(default)
    stale = EXPECTED_LINK | {"folder": "old"}
    refuse = await call(path, body | {"expected_repository": stale})
    assert _code(refuse) == (409, "repository_changed")
    assert github.asked == []
    assert store.of(RefinementRound) == []

    answer = await call(path, body | {"expected_repository": EXPECTED_LINK})
    assert (answer.status_code, answer.json()["repository_id"]) == (200, OLLAMA)
    if path == "/jobs":
        assert store.of(RefinementRound)[0].lane == "weekly"


async def test_new_rounds_and_read_tokens_respect_lane_overrides(
    store, github, call, lane_link
):
    """An explicit lane wins even when the workflow links to another repository."""
    read = await call(FLOW_TOKEN, {"lane": lane_link.lane})
    admitted = await call("/jobs", _asked(lane=lane_link.lane))
    for answer in (read, admitted):
        assert (answer.status_code, answer.json()["repository_id"]) == (200, OLLAMA)
    assert store.of(RefinementRound)[0].lane == lane_link.lane
    assert "GET /repositories/5" not in github.asked


@pytest.mark.parametrize("path", [FLOW_TOKEN, "/jobs"])
@pytest.mark.parametrize("changed", [{"repository_id": 5}, {"folder": "new-folder"}])
@pytest.mark.parametrize("when", ["before", "while-asking"])
async def test_a_custom_target_mismatch_stops_the_read_or_admission(
    store, github, call, lane_link, path, changed, when
):
    """Same-name replacement and folder-only relinking refuse the old expectation."""
    store.of(RepoSource)[1].full_name = store.of(RepoSource)[0].full_name

    def relink() -> None:
        """Change the lane's folder or connected repository."""
        if "folder" in changed:
            lane_link.folder = changed["folder"]
        else:
            lane_link.source_id = OTHER_SOURCE

    if when == "before":
        relink()
    else:
        github.meanwhile = relink
    body = {"lane": lane_link.lane, "expected_repository": EXPECTED_LINK}
    asked = body if path == FLOW_TOKEN else _asked(**body)

    answer = await call(path, asked)

    assert _code(answer) == (409, "repository_changed")
    assert (store.of(RefinementJob), store.of(RefinementRound), github.alive()) == (
        [],
        [],
        [],
    )
    if when == "before":
        assert github.asked == []
    else:
        assert "GET /repositories/5" not in github.asked
        assert github.made


async def test_a_valid_lane_link_cannot_restore_lost_github_access(
    store, github, call, lane_link
):
    """Current owner permissions still govern tokens and new jobs."""
    github.changed[PERMISSION] = (200, recorded("collaborator_permission_none"))
    body = {"lane": lane_link.lane, "expected_repository": EXPECTED_LINK}

    assert _code(await call(FLOW_TOKEN, body)) == (403, "no-access")
    assert _code(await call("/jobs", _asked(**body))) == (403, "no-access")
    assert (store.of(RefinementJob), store.of(RefinementRound), github.alive()) == (
        [],
        [],
        [],
    )
    assert NEWEST not in github.asked


async def test_custom_job_replay_stays_in_its_saved_lane_and_pin(
    store, github, call, lane_link
):
    """A relink does not move a job, and the same pair does not join another lane."""
    store.rows.append(
        WorkflowLaneRepository(
            workflow_id=WORKFLOW,
            lane="weekly",
            source_id=SOURCE,
            folder="",
            linked_at=NOW,
        )
    )
    request = _asked(lane=lane_link.lane, expected_repository=EXPECTED_LINK)
    admitted = await call("/jobs", request)
    assert admitted.status_code == 200
    github.asked.clear()

    assert _code(await call("/jobs", request | {"lane": "weekly"})) == (
        409,
        "job_taken",
    )
    assert _code(
        await call(
            "/jobs",
            SECOND_JOB | {"lane": "weekly", "expected_repository": EXPECTED_LINK},
        )
    ) == (409, "round_taken")
    lane_link.source_id = OTHER_SOURCE
    stale_retry = request | {
        "expected_repository": EXPECTED_LINK | {"repository_id": 5}
    }
    assert _code(await call("/jobs", stale_retry)) == (409, "repository_changed")
    assert (await call("/jobs", request)).json() == admitted.json()
    assert github.asked == []

    later = await call(
        "/jobs",
        SECOND_JOB | {"lane": lane_link.lane, "expected_repository": EXPECTED_LINK},
    )
    assert later.json() == admitted.json() | {"job_id": str(SECOND)}
    assert "GET /repositories/5" not in github.asked


@pytest.mark.parametrize(
    ("path", "body", "change", "refusal"),
    [
        ("/jobs", _asked(), _suspended, (403, "user_inactive")),
        ("/jobs", _asked(), _deleted, (404, "workflow_missing")),
        ("/jobs", _asked(), _closed, (404, "workflow_missing")),
        ("/jobs", _asked(), _disconnected, (409, "no_repository")),
        ("/jobs", _asked(), _relinked, (409, "disconnected")),
        ("/jobs", _asked(), _relinked_and_disconnected, (409, "disconnected")),
        ("/jobs", _asked(), _other_folder, (409, "disconnected")),
        ("/jobs", _asked(), _reinstalled, (409, "disconnected")),
        ("/jobs", _asked(), _reinstalled_under_the_reader, (409, "disconnected")),
        ("/jobs", _asked(), _other_github_account, (409, "disconnected")),
        ("/jobs", _asked(), _another_repository, (409, "disconnected")),
        ("/jobs", SECOND_JOB, _suspended, (403, "user_inactive")),
        ("/jobs", SECOND_JOB, _deleted, (404, "workflow_missing")),
        ("/jobs", SECOND_JOB, _closed, (404, "workflow_missing")),
        ("/jobs", SECOND_JOB, _disconnected, (409, "disconnected")),
        ("/jobs", SECOND_JOB, _reinstalled, (409, "disconnected")),
        ("/jobs", SECOND_JOB, _other_github_account, (409, "disconnected")),
        ("/jobs", SECOND_JOB, _another_repository, (409, "disconnected")),
        (JOB_TOKEN, READ, _ended, (409, "job_ended")),
        (JOB_TOKEN, READ, _suspended, (403, "user_inactive")),
        (JOB_TOKEN, READ, _disconnected, (409, "disconnected")),
        (JOB_TOKEN, WRITE, _ended, (409, "job_ended")),
        (JOB_TOKEN, WRITE, _suspended, (403, "user_inactive")),
        (JOB_TOKEN, WRITE, _disconnected, (409, "disconnected")),
        (JOB_TOKEN, WRITE, _deleted, (409, "workflow_deleted")),
        (JOB_TOKEN, WRITE, _closed, (409, "workflow_deleted")),
        (FLOW_TOKEN, None, _suspended, (403, "user_inactive")),
        (FLOW_TOKEN, None, _unlinked, (409, "no_repository")),
        (FLOW_TOKEN, None, _disconnected, (409, "no_repository")),
        (FLOW_TOKEN, None, _deleted, (409, "no_repository")),
        (FLOW_TOKEN, None, _closed, (403, "user_inactive")),
        (FLOW_TOKEN, None, _relinked, (409, "disconnected")),
        (FLOW_TOKEN, None, _relinked_and_disconnected, (409, "disconnected")),
        (FLOW_TOKEN, None, _reinstalled, (409, "disconnected")),
        (FLOW_TOKEN, None, _other_github_account, (409, "disconnected")),
        (FLOW_TOKEN, None, _another_repository, (409, "disconnected")),
        (FLOW_TOKEN, None, _handed_over, (409, "disconnected")),
        (JOB_TOKEN, READ, _reinstalled, (409, "disconnected")),
        (JOB_TOKEN, READ, _reinstalled_under_the_reader, (409, "disconnected")),
        (JOB_TOKEN, READ, _other_github_account, (409, "disconnected")),
        (JOB_TOKEN, READ, _another_repository, (409, "disconnected")),
        (JOB_TOKEN, WRITE, _reinstalled, (409, "disconnected")),
        (JOB_TOKEN, WRITE, _other_github_account, (409, "disconnected")),
        (JOB_TOKEN, WRITE, _another_repository, (409, "disconnected")),
        (JOB_TOKEN, WRITE, _only_reads, (403, "read_only")),
    ],
)
async def test_what_changes_while_github_answers_decides(
    store, github, inactive, call, path, body, change, refusal
):
    """The caller hears what it would a moment later, nothing is recorded, and the
    token GitHub just made is handed back to it."""
    if body != _asked():
        assert (await call("/jobs", _asked())).status_code == 200
    recorded_before = store.of(RefinementRound) + store.of(RefinementJob)
    github.meanwhile = lambda: change(store, inactive)
    assert _code(await call(path, body)) == refusal
    recorded_now = store.of(RefinementRound) + store.of(RefinementJob)
    assert len(recorded_now) == len(recorded_before)
    assert github.made
    assert github.alive() == []


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/jobs", _asked()),
        ("/jobs", SECOND_JOB),
        (JOB_TOKEN, READ),
        (JOB_TOKEN, WRITE),
        (FLOW_TOKEN, None),
    ],
)
async def test_no_connection_is_held_while_github_answers(
    store, github, call, path, body
):
    """One call may ask GitHub nine times, which would otherwise take the pool from
    every other request."""
    if body != _asked():
        assert (await call("/jobs", _asked())).status_code == 200
    held = github.watch(store)
    assert (await call(path, body)).status_code == 200
    assert github.asked
    assert held == [False] * len(github.asked)


async def test_a_key_that_no_longer_fits_while_github_answers_gets_nothing(
    store, github, inactive, call
):
    """The second look asks for the job's own key as the first one did."""
    await call("/jobs", _asked())
    github.meanwhile = lambda: _other_key(store, inactive)
    refused = await call(JOB_TOKEN, READ, account=JOB, key=KEY)
    assert (refused.status_code, refused.json()["detail"]) == (404, "no such job")
    assert github.alive() == []


@pytest.mark.parametrize("change", [_relinked, _unlinked])
async def test_a_jobs_token_does_not_rest_on_its_workflows_link(
    store, github, inactive, call, change
):
    """The round fixed the repository, so a link changed meanwhile ends no token."""
    await call("/jobs", _asked())
    github.meanwhile = lambda: change(store, inactive)
    answer = await call(JOB_TOKEN, WRITE, account=JOB, key=KEY)
    assert answer.json()["token"] == "ghs_write"
    assert github.alive() == ["ghs_write"]


MAY_ONLY_READ = (
    200,
    {**recorded("collaborator_permission_admin"), "permission": "read"},
)


@pytest.mark.parametrize(
    ("path", "body", "answers", "status", "given"),
    [
        ("/jobs", _asked(), {}, 200, []),
        ("/jobs", SECOND_JOB, {}, 200, []),
        ("/jobs", _asked(), {NEWEST: (409, {})}, 409, []),
        ("/jobs", _asked(), {NEWEST: (500, {})}, 502, []),
        ("/jobs", _asked(), {PERMISSION: (404, {})}, 403, []),
        (JOB_TOKEN, READ, {}, 200, [READ_TOKEN]),
        (JOB_TOKEN, READ, {PERMISSION: (404, {})}, 403, []),
        (JOB_TOKEN, WRITE, {}, 200, ["ghs_write"]),
        (JOB_TOKEN, WRITE, {PERMISSION: MAY_ONLY_READ}, 403, []),
        (FLOW_TOKEN, None, {}, 200, [PULLS_TOKEN]),
    ],
)
async def test_only_the_token_given_out_stays_alive(
    github, call, path, body, answers, status, given
):
    """The app makes a read token to ask GitHub its questions; it ends on every way
    out, unless it is the one the caller asked for."""
    if body != _asked():
        assert (await call("/jobs", _asked())).status_code == 200
    github.made.clear()
    github.revoked.clear()
    github.changed |= answers
    answer = await call(path, body)
    assert answer.status_code == status
    assert github.made
    assert github.alive() == given
    assert [t for t in github.made if t == answer.json().get("token")] == given


@pytest.mark.parametrize(
    ("path", "body"), [(JOB_TOKEN, READ), (JOB_TOKEN, WRITE), (FLOW_TOKEN, None)]
)
async def test_a_token_whose_caller_hung_up_ends(github, call, path, body):
    """Nobody receives it, so nobody could end it either."""
    assert (await call("/jobs", _asked())).status_code == 200
    github.made.clear()
    github.revoked.clear()
    await call(path, body, leaves=True)
    assert github.made
    assert github.alive() == []


@pytest.mark.parametrize(("path", "body"), [("/jobs", _asked()), (FLOW_TOKEN, None)])
async def test_a_call_cancelled_while_github_answers_ends_its_token(
    github, call, path, body
):
    """A server that shuts down cancels the calls still open."""
    asking = asyncio.create_task(call(path, body))

    def cancelled() -> None:
        """End the call at its next wait."""
        asking.cancel()

    # The first request makes the token, the second reads the repository.
    github.meanwhile = lambda: cancelled
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert github.made == [READ_TOKEN]
    assert github.alive() == []


async def test_a_token_github_does_not_take_back_is_still_not_given(
    store, github, inactive, call, caplog
):
    """It ends by itself within the hour; the log names the job, never the token."""
    await call("/jobs", _asked())
    github.asked.clear()
    github.changed["DELETE /installation/token"] = (500, {})
    github.meanwhile = lambda: _ended(store, inactive)
    assert _code(await call(JOB_TOKEN, READ, account=JOB, key=KEY)) == (
        409,
        "job_ended",
    )
    assert github.asked.count("DELETE /installation/token") == 1
    (line,) = (r.getMessage() for r in caplog.records if r.levelname == "WARNING")
    assert str(FIRST) in line
    assert READ_TOKEN not in line


@pytest.mark.parametrize("change", [_relinked, _other_folder, _unlinked])
async def test_a_later_job_does_not_rest_on_its_workflows_link(
    store, github, inactive, call, change
):
    """The round fixed the repository and folder, so a new link counts from the next."""
    first = (await call("/jobs", _asked())).json()
    github.meanwhile = lambda: change(store, inactive)
    second = await call("/jobs", SECOND_JOB)
    assert second.json() == first | {"job_id": str(SECOND)}
    assert (first["repository_id"], first["folder"]) == (OLLAMA, "")


def _stored_round(source_id: UUID, github_repo_id: int, folder: str) -> RefinementRound:
    """The round as another job of it stored it."""
    return RefinementRound(
        round_id=ROUND,
        workflow_id=WORKFLOW,
        user_id=OWNER,
        source_id=source_id,
        github_repo_id=github_repo_id,
        full_name="davidbzyk/Ollama",
        folder=folder,
        lane="",
        commit_sha=LATER,
    )


async def test_a_round_another_job_stored_while_github_answers_is_joined(
    store, github, call
):
    """What is stored wins, also over the folder this job read before."""

    def stored() -> None:
        """The workflow's folder changed just before the other job looked."""
        _other_folder(store, set())
        store.rows.append(_stored_round(SOURCE, OLLAMA, "environment"))

    github.meanwhile = stored
    joined = (await call("/jobs", _asked())).json()
    assert (joined["commit"], joined["folder"]) == (LATER, "environment")
    assert len(store.of(RefinementRound)) == 1


async def test_a_round_stored_on_another_repository_is_joined_when_asked_again(
    store, github, call
):
    """GitHub was asked about the first repository, which says nothing of this one."""

    def stored() -> None:
        """The workflow was linked elsewhere just before the other job looked."""
        _relinked(store, set())
        store.rows.append(_stored_round(OTHER_SOURCE, 5, ""))

    github.meanwhile = stored
    assert _code(await call("/jobs", _asked())) == (409, "disconnected")
    assert store.of(RefinementJob) == []
    github.asked.clear()
    github.changed["GET /repositories/5"] = (200, recorded("repository") | {"id": 5})
    assert (await call("/jobs", _asked())).json()["repository_id"] == 5
    assert "GET /repositories/5" in github.asked


async def test_two_first_jobs_at_once_share_the_commit_that_was_stored(store, call):
    """The one that loses the race answers with the winner's commit, not its own."""
    store.rivals = [_stored_round(SOURCE, OLLAMA, "")]
    assert (await call("/jobs", _asked())).json()["commit"] == LATER


async def test_concurrent_round_pin_with_a_different_folder_is_never_returned(
    store, call, lane_link
):
    """Check the committed pin again if another request wins the insert race."""
    winner = _stored_round(SOURCE, OLLAMA, "other")
    winner.lane = lane_link.lane
    store.rivals = [winner]

    answer = await call(
        "/jobs", _asked(lane=lane_link.lane, expected_repository=EXPECTED_LINK)
    )

    assert _code(answer) == (409, "repository_changed")
    assert [row.folder for row in store.of(RefinementRound)] == ["other"]


async def test_a_token_is_for_the_repository_the_job_was_admitted_for(
    store, github, call
):
    """Linking the workflow to another repository moves neither a running job nor the
    round's next one, and a job that only reads never gets a token that can push."""
    await call("/jobs", _asked())
    (link,) = store.of(WorkflowRepository)
    link.source_id = OTHER_SOURCE
    github.asked.clear()
    github.permissions.clear()
    answers = [
        await call(
            f"/jobs/{FIRST}/github-token", {"access": access}, account=JOB, key=KEY
        )
        for access in ("read", "write")
    ]
    assert [answer.json() for answer in answers] == [
        {"token": sent, "repository": "davidbzyk/Ollama", "default_branch": "main"}
        for sent in (READ_TOKEN, "ghs_write")
    ]
    assert {answer.headers["cache-control"] for answer in answers} == {"no-store"}
    assert github.alive() == [READ_TOKEN, "ghs_write"]
    assert [held.get("contents") for held in github.permissions] == [
        "read",
        "read",
        "write",
    ]
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    assert (await call("/jobs", second)).json()["repository_id"] == OLLAMA
    assert f"GET /repositories/{OLLAMA}" in github.asked
    assert "GET /repositories/5" not in github.asked


async def test_a_token_ends_with_the_owners_own_access(store, github, inactive, call):
    """Each token asks again whether the owner may read, may push, is still active and
    still connects the repository."""
    await call("/jobs", _asked())
    ask = {"account": JOB, "key": KEY}
    path = f"/jobs/{FIRST}/github-token"
    github.changed[PERMISSION] = MAY_ONLY_READ
    assert (await call(path, {"access": "read"}, **ask)).status_code == 200
    refused = await call(path, {"access": "write"}, **ask)
    assert _code(refused) == (403, "no-access")
    github.changed[PERMISSION] = (200, recorded("collaborator_permission_none"))
    assert _code(await call(path, {"access": "read"}, **ask)) == (403, "no-access")
    github.changed.clear()
    inactive.add(OWNER)
    assert _code(await call(path, {"access": "read"}, **ask)) == (403, "user_inactive")
    assert _code(await call("/jobs", _asked(job_id=str(SECOND)))) == (
        403,
        "user_inactive",
    )
    inactive.clear()
    store.of(RefinementRound)[0].source_id = None
    assert _code(await call(path, {"access": "read"}, **ask)) == (409, "disconnected")


def _refuses_tokens_asking(github: GitHub, word: bytes) -> None:
    """GitHub answers 422 to a token request that holds *word*, and mints the rest."""
    refused = {"message": "The permissions requested are not granted.", "status": "422"}
    app = github.app

    def refusing() -> Any:
        """The App over that GitHub."""
        built = app()
        transport = built._client._transport
        answer = transport.handler

        def handler(request: httpx.Request) -> httpx.Response:
            """The 422 for a token asked with *word*."""
            if word in request.content:
                return httpx.Response(422, json=refused)
            return answer(request)

        transport.handler = handler
        return built

    github.app = refusing


async def test_unapproved_write_permissions_say_so(github, call):
    """The owner has to approve them on GitHub, so the service gets the link."""
    await call("/jobs", _asked())
    (held,) = recorded("user_installations")["installations"]
    _refuses_tokens_asking(github, b'"write"')
    github.changed[f"GET /app/installations/{INSTALLATION}"] = (
        200,
        {**held, "permissions": {"contents": "read", "metadata": "read"}},
    )
    answer = await call(
        f"/jobs/{FIRST}/github-token", {"access": "write"}, account=JOB, key=KEY
    )
    assert _code(answer) == (409, "permissions_not_approved")
    assert answer.json()["detail"]["message"].endswith(f" at {held['html_url']}")


@pytest.mark.parametrize(
    ("folder", "changed", "refusal"),
    [
        ("no/such/folder", {}, (409, "folder_missing")),
        ("README.md", {}, (409, "folder_missing")),
        ("", {NEWEST: (404, recorded("commit_unknown_ref"))}, (409, "no_commit")),
        ("", {MINT: (404, recorded("installation_not_found"))}, (409, "disconnected")),
        ("", {NEWEST: (500, {})}, (502, "GitHub did not answer")),
    ],
)
async def test_a_repository_that_cannot_be_worked_on_starts_no_round(
    store, github, call, folder, changed, refusal
):
    """The service hears why, and a later try starts clean."""
    (link,) = store.of(WorkflowRepository)
    link.folder = folder
    github.changed = changed
    answer = await call("/jobs", _asked())
    detail = answer.json()["detail"]
    told = detail if isinstance(detail, str) else detail["code"]
    assert (answer.status_code, told) == refusal
    assert store.of(RefinementRound) + store.of(RefinementJob) == []


@pytest.mark.parametrize(
    ("folder", "tree"),
    [("environment", TREE), ("deep/evals", {**TREE, "truncated": True})],
)
async def test_a_linked_folder_is_part_of_the_answer(store, github, call, folder, tree):
    """The folder the owner chose, found at the commit; GitHub lists a very large
    repository only in part, so a folder it does not name is taken as there."""
    (link,) = store.of(WorkflowRepository)
    link.folder = folder
    github.changed[TREE_ROUTE] = (200, tree)
    answer = await call("/jobs", _asked())
    assert (answer.status_code, answer.json().get("folder")) == (200, folder)


async def test_the_service_reads_a_linked_repository_with_no_job(github, call):
    """It checks visibility and the last round's merge; it never gets a write token."""
    answer = await call(f"/workflows/{WORKFLOW}/github-token")
    assert answer.json()["token"] == PULLS_TOKEN
    # Access is checked on a plain read token; the one handed out lists pulls.
    plain = {"contents": "read", "metadata": "read"}
    assert github.permissions == [plain, plain | {"pull_requests": "read"}]
    assert github.alive() == [PULLS_TOKEN]
    unlinked = await call(f"/workflows/{SECOND_WORKFLOW}/github-token")
    assert _code(unlinked) == (409, "no_repository")


async def test_the_service_hears_which_agent_the_owner_picked(store, call):
    """The CLI, effort and the model's name as the CLI takes it, and no credential; with
    nothing picked the service runs its own default."""
    path = f"/workflows/{WORKFLOW}/agent"
    nothing = await call(path)
    assert (nothing.status_code, nothing.json()) == (200, {"agent": None})
    provider, kind = CredentialProvider.ANTHROPIC, CredentialKind.API_KEY
    key = stored_key(provider, kind, secret_ref="made-up")
    pick = UserPluginPick(
        user_id=OWNER,
        plugin="workflow-refinement",
        role="agent",
        agent="claude-code",
        model="anthropic/claude-opus-5-5",
        agent_options={"reasoning_effort": "high"},
        credential_id=key.credential_id,
    )
    store.rows += [key, pick]
    picked = {"cli": "claude-code", "model": "claude-opus-5-5", "effort": "high"}
    assert (await call(path)).json() == {"agent": picked}
    unknown = await call(f"/workflows/{UUID(int=77)}/agent")
    assert _code(unknown) == (404, "workflow_missing")


@pytest.mark.parametrize(
    ("listing", "code"),
    [({}, "permissions_not_approved"), ({"pull_requests": "read"}, "disconnected")],
)
async def test_a_refused_workflow_token_says_why(github, call, listing, code):
    """GitHub answers one 422 for a permission the installation lacks and for a
    repository out of its reach, so the installation's own permissions decide."""
    (held,) = recorded("user_installations")["installations"]
    _refuses_tokens_asking(github, b'"pull_requests"')
    github.changed[f"GET /app/installations/{INSTALLATION}"] = (
        200,
        {**held, "permissions": {"contents": "read", "metadata": "read"} | listing},
    )
    answer = await call(FLOW_TOKEN)
    assert _code(answer) == (409, code)
    if code == "permissions_not_approved":
        message = answer.json()["detail"]["message"]
        assert "Pull requests: read" in message
        assert message.endswith(f" at {held['html_url']}")
    # The token that passed the access check was made, and ended.
    assert github.made == [READ_TOKEN]
    assert github.alive() == []


async def test_an_app_removed_before_the_pulls_token_reads_as_disconnected(
    github, call
):
    """The App can be uninstalled between the access check and the second token."""
    _refuses_tokens_asking(github, b'"pull_requests"')
    github.changed[f"GET /app/installations/{INSTALLATION}"] = (
        404,
        recorded("installation_not_found"),
    )
    assert _code(await call(FLOW_TOKEN)) == (409, "disconnected")
    assert github.made == [READ_TOKEN]
    assert github.alive() == []


async def test_the_service_may_finish_a_dead_job_and_the_first_end_stands(store, call):
    """A machine that died cannot say so itself; a late word from it changes nothing."""
    await call("/jobs", _asked())
    second = _asked(job_id=str(SECOND), key_sha256=_sha256(OTHER_KEY))
    await call("/jobs", second)
    store.now = NOW + timedelta(minutes=5)
    assert (await call(f"/jobs/{FIRST}/finish")).status_code == 204
    store.now = NOW + timedelta(minutes=9)
    late = await call(f"/jobs/{FIRST}/finish", account=JOB, key=KEY)
    assert late.status_code == 204
    assert {job.job_id: job.ended_at for job in store.of(RefinementJob)} == {
        FIRST: NOW + timedelta(minutes=5),
        SECOND: None,
    }


async def test_admit_job_refuses_open_lane_removal_for_job_or_run_lane(
    store, call
) -> None:
    """Admitting a job on a deleting lane (or reading a run on one) returns 409."""
    from ge_api.db.tables import DataRemoval, TraceRun

    store.rows.extend(
        [
            DataRemoval(
                removal_id=UUID(int=99),
                scope="lane",
                owner_id=OWNER,
                workflow_id=WORKFLOW,
                lane="mac",
                remove_at=NOW,
                attempts=0,
                created_at=NOW,
            ),
            TraceRun(
                run_id=UUID(int=88),
                workflow_id=WORKFLOW,
                lane="mac",
                name="Run 1",
                folder="run-1",
                started_at=NOW,
                last_event_at=NOW,
                ended_at=NOW,
            ),
        ]
    )
    lane_job = await call("/jobs", _asked(lane="mac"))
    assert _code(lane_job) == (409, "lane_deleting")
    run_job = await call(
        "/jobs",
        _asked(
            job_id=str(SECOND),
            key_sha256=_sha256(OTHER_KEY),
            lane="",
            run={"lane": "mac", "folder": "run-1"},
        ),
    )
    assert _code(run_job) == (409, "lane_deleting")
    # Lane-less Master jobs also block while any lane of the workflow is deleting.
    master_job = await call(
        "/jobs",
        _asked(
            job_id=str(UUID(int=300)),
            key_sha256=_sha256(OTHER_KEY),
            lane="",
            run=None,
        ),
    )
    assert _code(master_job) == (409, "lane_deleting")
