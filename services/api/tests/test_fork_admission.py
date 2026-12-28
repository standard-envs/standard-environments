"""One optional fork-creation policy hook, bound through the app registration."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from openapi_contract_support import scoped_openapi
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import cli
from ge_api import main as api_main
from ge_api.db.tables import DraftRevision, Task, TaskDraft
from ge_api.main import create_app
from ge_api.services import authoring, bundles, forks, review
from ge_api.services.bundles import BundleMetadata, PreparedBundle
from ge_api.services.custom_benchmarks import BenchmarkFields
from ge_api.services.fork_admission import admit_fork, fork_admission_scope
from ge_core.models.review import ReviewDecision, ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.storage import ObjectStorage


class _Rows(list[Any]):
    """Rows a session statement returns, read as a Result or through `tuples()`."""

    def tuples(self) -> _Rows:
        """The same rows, as SQLAlchemy's Result.tuples() returns them."""
        return self

    def all(self) -> _Rows:
        """Every row, as Result.all() returns them."""
        return self


class _Session:
    """A session that answers only the reads the fork paths make before their work."""

    def __init__(
        self,
        *,
        scalars: list[list[Any]] | None = None,
        scalar: list[Any] | None = None,
        executes: list[list[Any]] | None = None,
        gets: dict[tuple[type[Any], Any], Any] | None = None,
    ) -> None:
        """Keep queued read answers in call order."""
        self.scalar_batches = [list(batch) for batch in (scalars or [])]
        self.scalar_values = list(scalar or [])
        self.executes = [_Rows(rows) for rows in (executes or [])]
        self.gets = gets or {}
        self.rollback_calls = 0

    async def rollback(self) -> None:
        """Count a handler's refusal rollback."""
        self.rollback_calls += 1

    async def scalars(self, _statement: object) -> list[Any]:
        """Return the next queued set of rows."""
        return self.scalar_batches.pop(0)

    async def execute(self, _statement: object) -> _Rows:
        """Return the next queued result, or an empty one."""
        return self.executes.pop(0) if self.executes else _Rows()

    async def scalar(self, _statement: object) -> Any:
        """Return the next queued single value, or None."""
        return self.scalar_values.pop(0) if self.scalar_values else None

    async def get(self, model: type[Any], key: Any) -> Any:
        """Return the queued row for *model* and *key*."""
        return self.gets.get((model, key))

    @asynccontextmanager
    async def begin_nested(self) -> Any:
        """Yield a savepoint with no database behind it."""
        yield

    async def flush(self) -> None:
        """Nothing to flush to a database in this unit test."""


class _Layered:
    """Storage with the layered capabilities draft authoring requires."""

    def get_prefix(self, *args: object, **kwargs: object) -> Any:
        """Unused by a denied or resumed draft."""

    def put_bytes(self, *args: object, **kwargs: object) -> Any:
        """Unused by a denied or resumed draft."""

    def put_dir_layered(self, *args: object, **kwargs: object) -> Any:
        """Unused by a denied or resumed draft."""

    def materialise_dir(self, *args: object, **kwargs: object) -> Any:
        """Unused by a denied or resumed draft."""


class _TaskSession(_Session):
    """A session that captures the task a mint adds and flushes."""

    def __init__(self, *, scalar: list[Any] | None = None) -> None:
        """Start with no added rows."""
        super().__init__(scalar=scalar)
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        """Keep the ORM row a mint builds."""
        self.added.append(row)

    async def flush(self) -> None:
        """Nothing to flush to a database in this unit test."""


def _task(name: str, **columns: Any) -> Task:
    """A visible runnable source row named *name* under another author."""
    values: dict[str, Any] = {
        "task_id": uuid4(),
        "org": "acme",
        "name": name,
        "version": 1,
        "digest": f"sha256:{uuid4().hex}",
        "archive_digest": f"sha256:{uuid4().hex}",
        "contributor_id": "someone-else",
        "state": ReviewState.ACCEPTED,
    }
    values.update(columns)
    return Task(**values)


def _principal() -> Principal:
    """A contributor making the fork."""
    return Principal(user_id="user-1", role=Role.CONTRIBUTOR)


def _storage() -> ObjectStorage:
    """Storage the batch must not touch when the policy denies."""
    return cast(ObjectStorage, object())


def _refusal() -> SpendRefused:
    """A policy refusal that carries no balance."""
    return SpendRefused(
        CeilingDecision(
            allowed=False,
            estimated_usd=0.0,
            remaining_usd=12.34,
            reason="billing setup required",
        )
    )


def _draft_rows(
    *,
    parent: Task,
    name: str = "copy",
    contributor_id: str = "user-1",
    base_task_id: UUID | None = None,
    organization_id: UUID | None = None,
) -> tuple[TaskDraft, DraftRevision]:
    """A draft and its current revision matching the tested fork parent or base."""
    revision = DraftRevision(
        revision_id=uuid4(),
        draft_id=uuid4(),
        parent_revision_id=None,
        sequence=1,
        manifest_digest="sha256:" + "ab" * 32,
        harbor_digest="sha256:" + "cd" * 32,
        created_by=contributor_id,
        created_at=datetime.now(UTC),
    )
    draft = TaskDraft(
        draft_id=revision.draft_id,
        contributor_id=contributor_id,
        org=parent.org,
        name=name,
        base_task_id=base_task_id,
        forked_from_digest=parent.digest if base_task_id is None else None,
        current_revision_id=revision.revision_id,
        organization_id=organization_id,
        created_at=datetime.now(UTC),
    )
    return draft, revision


async def _mint(
    monkeypatch: pytest.MonkeyPatch,
    *,
    draft: TaskDraft,
    revision: DraftRevision,
    parent: Task,
    base_task: Task | None,
    check_fork_policy: bool = True,
) -> tuple[Task, _TaskSession]:
    """Run the real mint with storage, taxonomy and inherit reads mocked out."""
    session = _TaskSession(scalar=[None, None])
    monkeypatch.setattr(review, "lock_task_identity", AsyncMock())
    monkeypatch.setattr(review, "org_refusal", AsyncMock(return_value=None))
    monkeypatch.setattr(review, "inherit_task_taxonomy", AsyncMock())
    monkeypatch.setattr(
        review, "harbor_content_digest_from_entries", lambda *_: revision.harbor_digest
    )

    @asynccontextmanager
    async def opened(*_args: object, **_kwargs: object) -> Any:
        """An empty view whose digest the patched hasher supplies."""
        yield SimpleNamespace(root=object(), entries=())

    monkeypatch.setattr(review, "parse_view", opened)
    monkeypatch.setattr(
        review,
        "parse_bundle_off_loop",
        AsyncMock(
            return_value=BundleMetadata(org=draft.org, name=draft.name, title="T")
        ),
    )
    monkeypatch.setattr(
        review,
        "resolve_taxonomy",
        AsyncMock(return_value=SimpleNamespace(domain=None, category=None)),
    )
    task, _metadata = await review.mint_task_from_revision(
        cast(AsyncSession, session),
        cast(ObjectStorage, object()),
        draft,
        revision,
        base_task=base_task,
        fork_parent=parent if base_task is None else None,
        state=ReviewState.DRAFT,
        refused_from=ReviewState.DRAFT,
        check_fork_policy=check_fork_policy,
    )
    return task, session


async def test_a_denying_fork_policy_refuses_the_batch_before_any_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One decision denies both parents before any copy or destination write."""
    first, second = _task("alpha"), _task("beta")
    session = _Session(
        scalars=[
            [first, second],
            [],
            [],
            [first, second],
            [first.task_id, second.task_id],
        ],
    )
    policy = AsyncMock(side_effect=_refusal())

    async def no_copy(*args: object, **kwargs: object) -> Task:
        """A batch refused before copies never reaches a fork insert."""
        raise AssertionError(f"fork copied despite denied policy: {args} {kwargs}")

    monkeypatch.setattr(forks, "fork_task", no_copy)
    with (
        fork_admission_scope(policy),
        pytest.raises(SpendRefused, match="billing setup required") as denied,
    ):
        await forks.fork_for_user(
            cast(AsyncSession, session),
            _storage(),
            _principal(),
            [first.task_id, second.task_id],
        )

    policy.assert_awaited_once_with(session, user_id="user-1")
    assert "12.34" not in str(denied.value)


async def test_an_invisible_source_still_answers_404_without_asking_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source authorization refuses a missing or unrunnable task before the policy."""
    parent = _task("alpha")
    session = _Session(scalars=[[parent], [], [parent], []])
    policy = AsyncMock(side_effect=AssertionError("policy asked for invisible source"))
    with (
        fork_admission_scope(policy),
        pytest.raises(forks.ForkSourceMissing, match=str(parent.task_id)),
    ):
        await forks.fork_for_user(
            cast(AsyncSession, session),
            _storage(),
            _principal(),
            [parent.task_id],
        )
    policy.assert_not_awaited()


async def test_a_second_fork_draft_save_refuses_before_consulting_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork draft still keyed to its parent cannot mint a second new task."""
    parent = _task("alpha")
    draft, revision = _draft_rows(parent=parent, contributor_id="author-1")
    session = _TaskSession(scalar=[None, uuid4()])
    monkeypatch.setattr(review, "lock_task_identity", AsyncMock())
    policy = AsyncMock(side_effect=AssertionError("policy asked a second time"))
    with (
        fork_admission_scope(policy),
        pytest.raises(review.IllegalTransition) as refused,
    ):
        await review.mint_task_from_revision(
            cast(AsyncSession, session),
            cast(ObjectStorage, object()),
            draft,
            revision,
            base_task=None,
            fork_parent=parent,
            state=ReviewState.DRAFT,
            refused_from=ReviewState.DRAFT,
        )
    assert "already exists" in (refused.value.reason or "")
    policy.assert_not_awaited()


async def test_the_batch_carries_the_checked_organization_to_every_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One allowed decision supplies the organization every task insert stores."""
    first, second = _task("alpha"), _task("beta")
    organization_id = uuid4()
    session = _Session(
        scalars=[
            [first, second],
            [],
            [],
            [first, second],
            [first.task_id, second.task_id],
        ],
    )
    policy = AsyncMock(return_value=organization_id)
    copies: list[dict[str, Any]] = []

    async def copy(
        _session: object,
        _storage: object,
        _principal: object,
        parent: Task,
        **kwargs: object,
    ) -> Any:
        """Record each copy's checked organization and return its new task."""
        fork = _task(
            str(kwargs["name"]), org=str(kwargs["org"]), contributor_id="user-1"
        )
        copies.append({"parent": parent.task_id, "fork": fork.task_id, **kwargs})
        return SimpleNamespace(task=fork)

    monkeypatch.setattr(forks, "fork_task", copy)
    monkeypatch.setattr(forks, "lock_task_identities", AsyncMock())
    with fork_admission_scope(policy):
        batch = await forks.fork_for_user(
            cast(AsyncSession, session),
            _storage(),
            _principal(),
            [first.task_id, second.task_id],
        )

    assert [item["parent"] for item in copies] == [first.task_id, second.task_id]
    assert [item["organization_id"] for item in copies] == [
        organization_id,
        organization_id,
    ]
    assert [fork.task_id for fork in batch.forks] == [item["fork"] for item in copies]


async def test_a_new_benchmark_in_the_batch_carries_the_checked_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch's new benchmark stores the same checked organization as its copies."""
    parent = _task("alpha")
    organization_id = uuid4()
    session = _Session(
        scalars=[[parent], [], [parent], [parent.task_id]],
    )
    policy = AsyncMock(return_value=organization_id)
    created = AsyncMock(return_value=SimpleNamespace(benchmark_id=uuid4()))

    async def copy(
        _session: object,
        _storage: object,
        _principal: object,
        _parent: Task,
        **kwargs: object,
    ) -> Any:
        """Return the batch's new fork."""
        fork = _task(
            str(kwargs["name"]),
            org=str(kwargs["org"]),
            contributor_id="user-1",
            visibility=TaskVisibility.PRIVATE,
            provenance=TaskProvenance.CONTRIBUTED,
        )
        return SimpleNamespace(task=fork)

    monkeypatch.setattr(forks, "create_custom_benchmark", created)
    monkeypatch.setattr(forks, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(forks, "append_forks", AsyncMock())
    monkeypatch.setattr(forks, "fork_task", copy)
    fields = BenchmarkFields(
        name="target",
        description="",
        domain_keys=(),
        capability_keys=(),
        environment_keys=(),
        tags=(),
    )
    with fork_admission_scope(policy):
        await forks.fork_for_user(
            cast(AsyncSession, session),
            _storage(),
            _principal(),
            [parent.task_id],
            new_benchmark=fields,
        )
    assert created.await_args.kwargs["organization_id"] == organization_id


async def test_a_prechecked_batch_org_is_carried_without_asking_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A builder-created target's checked organization is reused by its first batch."""
    parent = _task("alpha")
    organization_id = uuid4()
    session = _Session(
        scalars=[[parent], [], [parent], [parent.task_id]],
    )
    policy = AsyncMock(side_effect=AssertionError("policy asked a second time"))
    copies: list[dict[str, Any]] = []

    async def copy(
        _session: object,
        _storage: object,
        _principal: object,
        _parent: Task,
        **kwargs: object,
    ) -> Any:
        """Record the copy's carried organization."""
        copies.append(kwargs)
        return SimpleNamespace(task=_task(str(kwargs["name"]), org="user-1"))

    monkeypatch.setattr(forks, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(forks, "fork_task", copy)
    with fork_admission_scope(policy):
        await forks.fork_for_user(
            cast(AsyncSession, session),
            _storage(),
            _principal(),
            [parent.task_id],
            organization_id=organization_id,
            check_fork_policy=False,
        )
    policy.assert_not_awaited()
    assert [item["organization_id"] for item in copies] == [organization_id]


async def test_a_denying_fork_policy_refuses_a_new_named_draft_before_storing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bundle copies before locks; checks and policy refuse before insert."""
    parent = _task("alpha")
    session = _Session(scalar=[None])
    events: list[str] = []

    async def derive(*_args: object, **_kwargs: object) -> tuple[Any, str]:
        """Record the bundle copy before the locks."""
        events.append("derive")
        return SimpleNamespace(digest="sha256:m"), "sha256:h"

    async def lock(*_args: object, **_kwargs: object) -> None:
        """Record the identity locks after the copy."""
        events.append("lock")

    async def org_check(*_args: object, **_kwargs: object) -> None:
        """Pass the org check before the policy."""
        events.append("org")

    async def denied(*_args: object, **_kwargs: object) -> UUID | None:
        """Record the final policy refusal."""
        events.append("policy")
        raise _refusal()

    policy = AsyncMock(side_effect=denied)
    monkeypatch.setattr(authoring, "_fork_parent", AsyncMock(return_value=parent))
    monkeypatch.setattr(authoring, "lock_task_identities", lock)
    monkeypatch.setattr(authoring, "org_refusal", org_check)
    monkeypatch.setattr(authoring, "_derive_fork_bundle", derive)
    session.add_all = Mock()
    with (
        fork_admission_scope(policy),
        pytest.raises(SpendRefused, match="billing setup required"),
    ):
        await authoring.create_or_resume_fork_draft(
            cast(AsyncSession, session),
            cast(ObjectStorage, _Layered()),
            _principal(),
            parent.task_id,
            name="copy",
            org="acme",
        )
    policy.assert_awaited_once_with(session, user_id="user-1")
    assert events == ["derive", "lock", "org", "policy"]
    session.add_all.assert_not_called()


async def test_exact_fork_draft_resume_stays_200_when_the_policy_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resuming the exact draft already owned is previous work, not a new fork."""
    parent = _task("alpha")
    existing, revision = _draft_rows(parent=parent)
    session = _Session(
        scalar=[existing, None, existing],
        gets={(DraftRevision, revision.revision_id): revision},
    )
    policy = AsyncMock(side_effect=_refusal())
    monkeypatch.setattr(authoring, "_fork_parent", AsyncMock(return_value=parent))
    monkeypatch.setattr(authoring, "lock_task_identities", AsyncMock())
    with fork_admission_scope(policy):
        result = await authoring.create_or_resume_fork_draft(
            cast(AsyncSession, session),
            cast(ObjectStorage, _Layered()),
            _principal(),
            parent.task_id,
            name="copy",
            org="acme",
        )
    assert (result.created, result.draft.draft_id) == (False, existing.draft_id)
    policy.assert_not_awaited()


@pytest.mark.parametrize(
    "task_exists, refusal, message",
    [
        (True, None, "identity is unavailable"),
        (False, "org 'acme' is not one you belong to", "not one you belong to"),
    ],
)
async def test_collision_and_explicit_prefix_refusals_stay_409(
    monkeypatch: pytest.MonkeyPatch,
    task_exists: bool,
    refusal: str | None,
    message: str,
) -> None:
    """A taken name or an explicit unauthorized org refuses before any draft insert."""
    parent = _task("alpha")
    session = _Session(scalar=[None, task_exists])
    policy = AsyncMock(return_value=uuid4())
    monkeypatch.setattr(authoring, "_fork_parent", AsyncMock(return_value=parent))
    monkeypatch.setattr(
        authoring,
        "_derive_fork_bundle",
        AsyncMock(return_value=(SimpleNamespace(digest="sha256:m"), "sha256:h")),
    )
    monkeypatch.setattr(authoring, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(authoring, "org_refusal", AsyncMock(return_value=refusal))
    with (
        fork_admission_scope(policy),
        pytest.raises(authoring.AuthoringConflict, match=message),
    ):
        await authoring.create_or_resume_fork_draft(
            cast(AsyncSession, session),
            cast(ObjectStorage, _Layered()),
            _principal(),
            parent.task_id,
            name="copy",
            org="acme",
        )
    policy.assert_not_awaited()


async def test_first_mint_re_resolves_the_policy_as_author_and_stores_its_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First save asks for the draft's author and carries the returned organization."""
    parent = _task("alpha")
    draft, revision = _draft_rows(parent=parent, contributor_id="author-1")
    organization_id = uuid4()
    policy = AsyncMock(return_value=organization_id)
    with fork_admission_scope(policy):
        task, session = await _mint(
            monkeypatch,
            draft=draft,
            revision=revision,
            parent=parent,
            base_task=None,
        )
    policy.assert_awaited_once_with(session, user_id="author-1")
    assert (task.contributor_id, task.organization_id) == ("author-1", organization_id)
    assert draft.organization_id == organization_id


async def test_review_approval_mint_does_not_consult_the_fork_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer's seal carries the organization stored on the draft."""
    parent = _task("alpha")
    stored = uuid4()
    draft, revision = _draft_rows(
        parent=parent, contributor_id="author-1", organization_id=stored
    )
    policy = AsyncMock(side_effect=AssertionError("policy asked on approval"))
    with fork_admission_scope(policy):
        task, _session = await _mint(
            monkeypatch,
            draft=draft,
            revision=revision,
            parent=parent,
            base_task=None,
            check_fork_policy=False,
        )
    policy.assert_not_awaited()
    assert task.organization_id == stored


async def test_review_approval_re_admits_a_legacy_fork_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seal asks the policy for a pre-migration fork draft with no stored org."""
    parent = _task("alpha")
    draft, revision = _draft_rows(parent=parent, contributor_id="author-1")
    organization_id = uuid4()
    policy = AsyncMock(return_value=organization_id)
    with fork_admission_scope(policy):
        task, session = await _mint(
            monkeypatch,
            draft=draft,
            revision=revision,
            parent=parent,
            base_task=None,
            check_fork_policy=False,
        )
    policy.assert_awaited_once_with(session, user_id="author-1")
    assert (task.contributor_id, task.organization_id) == ("author-1", organization_id)
    assert draft.organization_id == organization_id


async def test_review_approval_refuses_a_legacy_fork_draft_when_the_policy_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-admitted legacy draft propagates the contributor's policy refusal."""
    parent = _task("alpha")
    draft, revision = _draft_rows(parent=parent, contributor_id="author-1")
    policy = AsyncMock(side_effect=_refusal())
    with (
        fork_admission_scope(policy),
        pytest.raises(SpendRefused, match="billing setup required") as denied,
    ):
        await _mint(
            monkeypatch,
            draft=draft,
            revision=revision,
            parent=parent,
            base_task=None,
            check_fork_policy=False,
        )
    policy.assert_awaited_once()
    assert policy.await_args.kwargs["user_id"] == "author-1"
    assert draft.organization_id is None
    assert "12.34" not in str(denied.value)


async def test_review_decision_maps_refused_legacy_fork_to_an_amount_free_402(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The approval handler says the contributor's fork was refused, without amounts."""
    from fastapi import HTTPException

    from ge_api.routers import review as review_router
    from ge_api.schemas import DecisionCreate

    submission_id = uuid4()
    submission = SimpleNamespace(submission_id=submission_id)
    monkeypatch.setattr(
        review_router, "_get_submission", AsyncMock(return_value=submission)
    )
    monkeypatch.setattr(review_router, "decide", AsyncMock(side_effect=_refusal()))
    with pytest.raises(HTTPException) as refused:
        await review_router.create_decision(
            reviewer=_principal(),
            session=cast(AsyncSession, object()),
            storage=_storage(),
            submission_id=submission_id,
            body=DecisionCreate(decision=ReviewDecision.APPROVE),
        )
    assert refused.value.status_code == 402
    detail = str(refused.value.detail)
    assert "contributor's fork was refused" in detail.lower()
    assert "reviewer" not in detail.lower()
    assert "12.34" not in detail and "$" not in detail


async def test_first_mint_checks_org_refusal_before_asking_the_fork_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unauthorized task org stays a refusal without consuming a policy decision."""
    parent = _task("alpha")
    draft, revision = _draft_rows(parent=parent, contributor_id="author-1")
    session = _TaskSession(scalar=[None, None])
    monkeypatch.setattr(review, "lock_task_identity", AsyncMock())
    monkeypatch.setattr(
        review, "org_refusal", AsyncMock(return_value="org 'acme' is not yours")
    )
    policy = AsyncMock(side_effect=AssertionError("policy asked before org refusal"))
    with (
        fork_admission_scope(policy),
        pytest.raises(review.IllegalTransition) as refused,
    ):
        await review.mint_task_from_revision(
            cast(AsyncSession, session),
            cast(ObjectStorage, object()),
            draft,
            revision,
            base_task=None,
            fork_parent=parent,
            state=ReviewState.DRAFT,
            refused_from=ReviewState.DRAFT,
        )
    assert refused.value.reason == "org 'acme' is not yours"
    policy.assert_not_awaited()


async def test_ordinary_edit_mint_does_not_consult_the_fork_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing a saved task is not a first fork mint."""
    base = _task(
        "copy",
        contributor_id="author-1",
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
        superseded_by_task_id=None,
    )
    draft, revision = _draft_rows(
        parent=base, contributor_id="author-1", base_task_id=base.task_id
    )
    policy = AsyncMock(side_effect=AssertionError("policy asked on ordinary edit"))
    with fork_admission_scope(policy):
        task, _session = await _mint(
            monkeypatch,
            draft=draft,
            revision=revision,
            parent=base,
            base_task=base,
        )
    policy.assert_not_awaited()
    assert (task.version, task.organization_id) == (2, None)


async def test_a_fork_update_does_not_consult_the_fork_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Update extends an existing fork line without a new creation decision."""
    prior = SimpleNamespace(
        org="u1",
        name="t-fork",
        version=1,
        forked_from_digest="sha256:" + "a" * 64,
        provenance=TaskProvenance.CONTRIBUTED,
    )

    class _IndexSession(_Session):
        """Answer the indexer's line read and capture its created task."""

        added: list[Any]

        async def execute(self, statement: object) -> _Rows:
            """Return the prior line row for its newest-version read."""
            if "tasks.version" in str(statement):
                return _Rows([prior])
            return _Rows()

        def add(self, _row: Any) -> None:
            """Keep no validity gate row in this unit test."""

    session = _IndexSession()
    session.added = []
    session.add_all = lambda rows: session.added.extend(rows)  # type: ignore[method-assign]
    session.flush = AsyncMock()  # type: ignore[method-assign]
    session.scalar = AsyncMock(return_value="u1")  # type: ignore[method-assign]
    session.scalars = AsyncMock(return_value=[])  # type: ignore[method-assign]
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", AsyncMock(return_value=[None]))
    monkeypatch.setattr(bundles, "_supersede", AsyncMock())
    monkeypatch.setattr(
        bundles,
        "resolve_taxonomies",
        AsyncMock(return_value=[SimpleNamespace(domain=None, category=None)]),
    )
    item = PreparedBundle(
        metadata=BundleMetadata(org="u1", name="t-fork", title="T"),
        digest="sha256:" + "b" * 64,
        stored=SimpleNamespace(digest="sha256:" + "b" * 64, size_bytes=1),  # type: ignore[arg-type]
    )
    policy = AsyncMock(side_effect=AssertionError("policy asked on fork update"))
    with fork_admission_scope(policy):
        (result,) = await bundles.index_prepared_bundles(
            cast(AsyncSession, session),
            _principal(),
            [item],
            forked_from_digest="sha256:" + "a" * 64,
            extend_line=True,
        )
    policy.assert_not_awaited()
    assert (result.created, result.task.version, result.task.organization_id) == (
        True,
        2,
        None,
    )


async def test_an_ordinary_push_does_not_consult_the_fork_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pushing a new task is not fork creation."""

    class _IndexSession(_Session):
        """Capture added rows with no database behind the indexer."""

        def __init__(self) -> None:
            """Start with no added rows."""
            super().__init__()
            self.added: list[Any] = []

        def add(self, _row: Any) -> None:
            """Keep no validity gate row in this unit test."""

    session = _IndexSession()
    session.add_all = lambda rows: session.added.extend(rows)  # type: ignore[method-assign]
    session.flush = AsyncMock()  # type: ignore[method-assign]
    session.scalar = AsyncMock(return_value="u1")  # type: ignore[method-assign]
    session.scalars = AsyncMock(return_value=[])  # type: ignore[method-assign]
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", AsyncMock(return_value=[None]))
    monkeypatch.setattr(
        bundles,
        "resolve_taxonomies",
        AsyncMock(return_value=[SimpleNamespace(domain=None, category=None)]),
    )
    item = PreparedBundle(
        metadata=BundleMetadata(org="u1", name="new-task", title="T"),
        digest="sha256:" + "b" * 64,
        stored=SimpleNamespace(digest="sha256:" + "c" * 64, size_bytes=1),  # type: ignore[arg-type]
    )
    policy = AsyncMock(side_effect=AssertionError("policy asked on ordinary push"))
    with fork_admission_scope(policy):
        (result,) = await bundles.index_prepared_bundles(
            cast(AsyncSession, session), _principal(), [item]
        )
    policy.assert_not_awaited()
    assert (result.created, result.task.version, result.task.organization_id) == (
        True,
        1,
        None,
    )


async def test_create_app_binds_and_propagates_the_fork_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each API request runs under the fork policy its app registered."""
    monkeypatch.setattr(api_main.TimedFastAPI, "include_router", Mock())
    payer = uuid4()
    session = AsyncMock()
    policy = AsyncMock(return_value=payer)
    app = create_app(fork_admission=policy)

    @app.get("/fork-check")
    async def fork_check() -> str | None:
        """Return the organization the bound policy supplied."""
        return str(await admit_fork(session, user_id="ann"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/fork-check")
    assert response.json() == str(payer)
    policy.assert_awaited_once_with(session, user_id="ann")


def test_operator_command_binds_the_fork_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ge-ingest` runs its command inside the registered fork policy scope."""
    session = AsyncMock()
    payer = uuid4()
    policy = AsyncMock(return_value=payer)

    async def run_fork(_args: object) -> int:
        """Read the policy from the command's bound context."""
        assert await admit_fork(session, user_id="operator") == payer
        return 0

    monkeypatch.setattr(cli, "_run_fork", run_fork)
    assert (
        cli.main(["fork", str(UUID(int=1)), "--name", "copy"], fork_admission=policy)
        == 0
    )
    policy.assert_awaited_once_with(session, user_id="operator")


def _fork_args(parent: Task) -> Any:
    """The operator fork command's parsed arguments for *parent*."""
    return SimpleNamespace(
        task_id=str(parent.task_id), name="copy", org=None, as_user="operator"
    )


def _hosted_operator(
    monkeypatch: pytest.MonkeyPatch,
    session: _Session,
) -> tuple[AsyncMock, AsyncMock]:
    """Patch the operator session, storage and copy for a hosted fork run."""

    @asynccontextmanager
    async def scope() -> Any:
        """Yield the session the operator command owns."""
        yield session

    fork_spy = AsyncMock()
    monkeypatch.setattr(cli, "get_settings", lambda: object())
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: object())
    monkeypatch.setattr(cli, "fork_task", fork_spy)
    return fork_spy, AsyncMock(side_effect=AssertionError("created missing user"))


async def test_hosted_operator_requires_an_existing_signable_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A policy-bound operator fork does not create its as-user account."""
    parent = _task("alpha")
    session = _Session()
    fork_spy, ensure_user = _hosted_operator(monkeypatch, session)
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    monkeypatch.setattr(
        cli.DatabasePrincipalRepository, "read_principal", AsyncMock(return_value=None)
    )
    policy = AsyncMock(side_effect=AssertionError("policy asked for missing subject"))
    with fork_admission_scope(policy):
        assert await cli._run_fork(_fork_args(parent)) == 2
    ensure_user.assert_not_awaited()
    fork_spy.assert_not_awaited()
    policy.assert_not_awaited()


async def test_hosted_operator_requires_a_runnable_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A policy-bound operator fork refuses a source the subject cannot run."""
    parent = _task("alpha")
    session = _Session(scalars=[[parent], []])
    fork_spy, _ensure_user = _hosted_operator(monkeypatch, session)
    session.gets[(Task, parent.task_id)] = parent
    monkeypatch.setattr(
        cli.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=_principal()),
    )
    policy = AsyncMock(side_effect=AssertionError("policy asked for unrunnable source"))
    with fork_admission_scope(policy):
        assert await cli._run_fork(_fork_args(parent)) == 2
    fork_spy.assert_not_awaited()
    policy.assert_not_awaited()


async def test_hosted_operator_rechecks_runnable_under_source_locks_before_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked source is refused at the locked recheck before policy or copy."""
    parent = _task("alpha")
    session = _Session(scalars=[[parent], []], scalar=[True])
    session.gets[(Task, parent.task_id)] = parent
    fork_spy, _ensure_user = _hosted_operator(monkeypatch, session)
    monkeypatch.setattr(
        cli.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=_principal()),
    )
    lock = AsyncMock()
    monkeypatch.setattr(forks, "lock_in_id_order", lock)
    policy = AsyncMock(side_effect=AssertionError("policy asked after locked refusal"))
    with fork_admission_scope(policy):
        assert await cli._run_fork(_fork_args(parent)) == 2
    lock.assert_awaited_once()
    fork_spy.assert_not_awaited()
    policy.assert_not_awaited()


async def test_hosted_operator_locks_identities_before_source_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source and fork identities lock before task/benchmark rows, matching deletion."""
    parent = _task("alpha")
    session = _Session(scalars=[[parent], []], scalar=[True])
    session.gets[(Task, parent.task_id)] = parent
    fork_spy, _ensure_user = _hosted_operator(monkeypatch, session)
    monkeypatch.setattr(
        cli.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=_principal()),
    )
    order: list[str] = []
    identities = AsyncMock(side_effect=lambda *_args: order.append("identity"))

    async def lock_rows(*_args: object, **_kwargs: object) -> None:
        """Record the benchmark/task side of lock_fork_sources."""
        order.append("rows")

    monkeypatch.setattr(cli, "lock_task_identities", identities, raising=False)
    monkeypatch.setattr(forks, "lock_in_id_order", lock_rows)
    policy = AsyncMock(side_effect=AssertionError("policy asked after locked refusal"))
    with fork_admission_scope(policy):
        assert await cli._run_fork(_fork_args(parent)) == 2
    assert order == ["identity", "rows"]
    assert set(identities.await_args.args[1]) == {("acme", "alpha"), ("acme", "copy")}
    fork_spy.assert_not_awaited()
    policy.assert_not_awaited()


async def test_hosted_operator_passes_the_checked_org_and_denial_exits_2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decision's organization reaches `fork_task`; a refusal exits cleanly."""
    parent = _task("alpha")
    organization_id = uuid4()
    fork = _task(
        "copy",
        org="operator",
        contributor_id="operator",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    session = _Session(scalars=[[parent], [parent.task_id]] * 3)
    session.gets[(Task, parent.task_id)] = parent
    fork_spy, _ensure_user = _hosted_operator(monkeypatch, session)
    fork_spy.return_value = SimpleNamespace(
        task=fork, digest="sha256:d", archive_digest="sha256:a", created=True
    )
    monkeypatch.setattr(
        cli.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=_principal()),
    )
    policy = AsyncMock(return_value=organization_id)
    with fork_admission_scope(policy):
        assert await cli._run_fork(_fork_args(parent)) == 0
    assert fork_spy.await_args.kwargs["organization_id"] == organization_id

    fork_spy.reset_mock()
    policy.side_effect = _refusal()
    with fork_admission_scope(policy):
        assert await cli._run_fork(_fork_args(parent)) == 2
    fork_spy.assert_not_awaited()
    assert session.rollback_calls == 1

    fork_spy.side_effect = cli.ForkRefused("name is taken")
    policy.side_effect = None
    policy.return_value = organization_id
    with fork_admission_scope(policy):
        assert await cli._run_fork(_fork_args(parent)) == 2
    assert session.rollback_calls == 2


async def test_unbound_operator_fork_keeps_legacy_user_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no policy bound the public dev command still creates its missing admin."""
    parent = _task("alpha")
    session = _Session()
    session.gets[(Task, parent.task_id)] = parent
    fork_spy, _ensure_user = _hosted_operator(monkeypatch, session)
    ensure_user = AsyncMock(return_value=_principal())
    monkeypatch.setattr(cli, "_ensure_user", ensure_user)
    fork = _task(
        "copy",
        org="user-1",
        contributor_id="user-1",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    fork_spy.return_value = SimpleNamespace(
        task=fork, digest="sha256:d", archive_digest="sha256:a", created=True
    )
    assert await cli._run_fork(_fork_args(parent)) == 0
    ensure_user.assert_awaited_once()
    assert fork_spy.await_args.kwargs["organization_id"] is None


def test_openapi_names_the_fork_policy_402_on_creation_routes() -> None:
    """The API contract tells clients that fork creation can be refused with 402."""
    tool_path = "/task-qa/runtime/{session_id}/{generation}/tools"
    document = scoped_openapi(
        create_app(),
        "/forks",
        "/tasks/{task_id}/fork",
        "/drafts/{draft_id}/versions",
        tool_path,
    )
    for path in ("/forks", "/tasks/{task_id}/fork", "/drafts/{draft_id}/versions"):
        response = document["paths"][path]["post"]["responses"]["402"]
        assert "refused" in response["description"].lower()
    assert "402" in document["paths"][tool_path]["post"]["responses"]


def test_openapi_names_the_contributor_fork_402_on_review_decision() -> None:
    """The approval contract names a contributor's refused fork as a 402."""
    path = "/review/submissions/{submission_id}/decision"
    document = scoped_openapi(create_app(), path)
    response = document["paths"][path]["post"]["responses"]["402"]
    assert "contributor's fork was refused" in response["description"].lower()


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.LAB])
async def test_only_writers_can_copy_a_public_fork_without_run_rights(
    role: Role,
) -> None:
    """Writers can copy published forks. Updates still need run rights."""
    from sqlalchemy.dialects import postgresql

    principal = Principal(user_id="user-1", role=role)
    parent = _task(
        "alpha",
        visibility=TaskVisibility.PUBLIC_FORK,
        forked_from_digest="sha256:" + "d" * 64,
    )
    compiled: list[str] = []

    class _CaptureSession(_Session):
        """Record compiled SQL for each scalars/scalar read."""

        async def scalars(self, statement: Any) -> list[Any]:
            compiled.append(
                " ".join(
                    str(
                        statement.compile(
                            dialect=postgresql.dialect(),
                            compile_kwargs={"literal_binds": True},
                        )
                    ).split()
                )
            )
            return await super().scalars(statement)

        async def scalar(self, statement: Any) -> Any:
            compiled.append(
                " ".join(
                    str(
                        statement.compile(
                            dialect=postgresql.dialect(),
                            compile_kwargs={"literal_binds": True},
                        )
                    ).split()
                )
            )
            return await super().scalar(statement)

    session = _CaptureSession(scalars=[[parent], [parent.task_id]])
    await forks.lock_fork_sources(
        cast(AsyncSession, session), principal, [parent.task_id]
    )
    fork_sql = compiled[-1]
    assert ("tasks.visibility = 'public_fork'" in fork_sql) is (
        role is Role.CONTRIBUTOR
    )
    assert "task_run_returns" not in fork_sql

    draft_session = _CaptureSession(scalar=[parent])
    await authoring._fork_parent(
        cast(AsyncSession, draft_session), principal, parent.task_id
    )
    draft_sql = compiled[-1]
    assert ("tasks.visibility = 'public_fork'" in draft_sql) is (
        role is Role.CONTRIBUTOR
    )
    assert "task_run_returns" not in draft_sql

    from ge_api.services.task_reads import fork_origins_query

    origin_sql = " ".join(
        str(
            fork_origins_query(
                _principal(), sa.select(sa.literal(parent.digest))
            ).compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
    assert "FILTER (WHERE" in origin_sql
    filter_sql = origin_sql.split("FILTER (WHERE", 1)[1].split("AS runnable", 1)[0]
    assert "public_fork" not in filter_sql
    assert "task_run_returns" not in filter_sql

    from ge_api.services import fork_updates

    fork_row = _task(
        "beta-fork",
        contributor_id="user-1",
        forked_from_digest=parent.digest,
    )
    newer = _task("alpha", version=2, visibility=TaskVisibility.PUBLIC_FORK)
    update_session = _CaptureSession(
        scalar=[fork_row, parent.digest, parent, newer, True]
    )
    await fork_updates._sources(
        cast(AsyncSession, update_session), _principal(), fork_row.task_id, lock=False
    )
    update_sql = compiled[-1]
    assert "public_fork" not in update_sql
    assert "task_run_returns" not in update_sql


@pytest.mark.parametrize(
    ("owned", "reviewed", "published", "retain"),
    [
        (True, False, True, True),
        (True, True, False, True),
        (True, True, True, False),
        (False, False, False, False),
    ],
)
async def test_mixed_update_preserves_restricted_origin(
    monkeypatch: pytest.MonkeyPatch,
    owned: bool,
    reviewed: bool,
    published: bool,
    retain: bool,
) -> None:
    """Keeping files must preserve both private and unreviewed origins."""
    from ge_api.services import fork_updates as updates

    base = _task(
        "source",
        digest="sha256:" + "a" * 64,
        state=ReviewState.ACCEPTED if reviewed else ReviewState.DRAFT,
        visibility=TaskVisibility.PUBLIC_FORK if published else TaskVisibility.PRIVATE,
        forked_from_digest="sha256:" + "e" * 64,
    )
    target = _task("source", version=2, digest="sha256:" + "b" * 64)
    fork = _task(
        "copy",
        contributor_id="user-1",
        digest="sha256:" + "c" * 64,
        forked_from_digest=base.digest,
        visibility=TaskVisibility.PRIVATE,
        state=ReviewState.DRAFT,
    )
    new = _task("copy", version=2, contributor_id="user-1", digest="sha256:" + "d" * 64)
    sources = fork, base, target
    bundle = PreparedBundle(
        metadata=BundleMetadata(org="acme", name="copy", title="Copy"),
        digest=new.digest,
        stored=SimpleNamespace(digest=new.archive_digest, size_bytes=1),  # type: ignore[arg-type]
    )
    prepared = updates.PreparedForkUpdate(
        fork.task_id, 2, updates._source_snapshot(sources), bundle, owned, True
    )
    index = AsyncMock(return_value=SimpleNamespace(task=new))
    catch_up = AsyncMock()
    monkeypatch.setattr(updates, "_sources", AsyncMock(return_value=sources))
    monkeypatch.setattr(updates, "_require_saved_draft", AsyncMock(return_value=None))
    monkeypatch.setattr(updates, "index_prepared_bundle", index)
    monkeypatch.setattr(updates, "_catch_up", catch_up)
    monkeypatch.setattr(updates, "_bind_images", AsyncMock())
    monkeypatch.setattr(updates, "inherit_task_taxonomy", AsyncMock(return_value=True))
    monkeypatch.setattr(updates, "repoint_members", AsyncMock())
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    session.execute.return_value = _Rows(
        [
            SimpleNamespace(
                digest=fork.digest,
                contributor_id=fork.contributor_id,
                parent_digest=base.digest,
                state=fork.state.value,
                visibility=fork.visibility.value,
                signed_in_readable=False,
                catchup_digests=[],
            ),
            SimpleNamespace(
                digest=base.digest,
                contributor_id=base.contributor_id,
                parent_digest=base.forked_from_digest,
                state=base.state.value,
                visibility=base.visibility.value,
                signed_in_readable=published,
                catchup_digests=[],
            ),
        ]
    )
    await updates.apply_prepared_update(session, _principal(), prepared=prepared)
    expected_parent = base.digest if retain else target.digest
    assert index.await_args is not None
    assert index.await_args.kwargs["forked_from_digest"] == expected_parent
    assert new.state == (ReviewState.DRAFT if owned else ReviewState.ACCEPTED)
    if retain:
        catch_up.assert_awaited_once_with(session, new, target)
    else:
        catch_up.assert_not_awaited()


@pytest.mark.parametrize(
    ("audience", "prior", "publishable", "differs", "refused"),
    [
        ("private", "previous", False, False, True),
        ("private", "previous", False, True, True),
        ("private", "previous", True, False, False),
        ("private", "none", False, False, False),
        ("private", "same", False, False, False),
        ("private", "none", False, True, False),
        ("published", "none", False, False, True),
        ("published", "previous", False, False, True),
        ("published", "none", True, True, True),
        ("published", "previous", True, False, False),
        ("benchmark", "none", True, True, True),
        ("benchmark", "none", False, False, True),
        ("benchmark", "none", True, False, False),
    ],
)
async def test_same_version_update_preserves_restricted_catchup(
    monkeypatch: pytest.MonkeyPatch,
    audience: str,
    prior: str,
    publishable: bool,
    differs: bool,
    refused: bool,
) -> None:
    """Keep restricted sources and prevent new private inputs on published copies."""
    from ge_api.services import canonical_task_counts
    from ge_api.services import fork_updates as updates

    fork = _task(
        "copy",
        contributor_id="user-1",
        version=3,
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest="sha256:" + "a" * 64,
        digest="sha256:" + "b" * 64,
        archive_digest="sha256:" + "c" * 64,
    )
    base = _task("source", version=2, digest="sha256:" + "d" * 64)
    target = _task("source", version=3, digest="sha256:" + "e" * 64)
    sources = fork, base, target
    archive = fork.archive_digest
    bundle = PreparedBundle(
        metadata=BundleMetadata(org=fork.org, name=fork.name, title="Copy"),
        digest=fork.digest,
        stored=SimpleNamespace(  # type: ignore[arg-type]
            digest="sha256:" + "f" * 64 if differs else archive, size_bytes=1
        ),
    )
    prepared = updates.PreparedForkUpdate(
        fork.task_id, 3, updates._source_snapshot(sources), bundle, True, differs
    )
    session = AsyncMock(spec=AsyncSession)
    lock_keys = AsyncMock()
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock_keys)
    # Publication may change after preparation and before the locked reload.
    if audience == "published":
        fork.visibility = TaskVisibility.PUBLIC_FORK

    def lookup(statement: Any) -> str | bool | None:
        """Match the exact catch-up lookup or the independent public grants."""
        lock_keys.assert_awaited_once_with(session, keys=[fork.task_id])
        sql = str(statement)
        if "fork_catchups" in sql:
            return {"previous": base.digest, "same": target.digest}.get(prior)
        assert "custom_benchmarks" in sql and "task_run_returns" in sql
        return audience == "benchmark"

    session.scalar.side_effect = lookup
    can_publish = AsyncMock(return_value=publishable)
    catch_up = AsyncMock(return_value=fork)
    monkeypatch.setattr(updates, "_sources", AsyncMock(return_value=sources))
    monkeypatch.setattr(
        updates,
        "_require_saved_draft",
        AsyncMock(return_value=TaskDraft(base_task_id=fork.task_id)),
    )
    monkeypatch.setattr(updates, "fork_lineage_publishable", can_publish)
    monkeypatch.setattr(updates, "_refuse_kept", AsyncMock())
    monkeypatch.setattr(updates, "_catch_up", catch_up)
    follow = AsyncMock()
    monkeypatch.setattr(updates, "_follow_draft", follow)
    principal = (
        Principal(user_id="user-1", role=Role.ADMIN)
        if audience == "benchmark"
        else _principal()
    )
    update = updates.apply_prepared_update(session, principal, prepared=prepared)
    if refused:
        with pytest.raises(updates.ForkUpdateRefused, match="publication"):
            await update
        assert fork.archive_digest == archive
        catch_up.assert_not_awaited()
        follow.assert_not_awaited()
    else:
        await update
        catch_up.assert_awaited_once_with(session, fork, target)
        if differs:
            assert fork.archive_digest == bundle.stored.digest
            follow.assert_awaited_once()
    lock_keys.assert_awaited_once_with(session, keys=[fork.task_id])
    if audience != "private" and not differs:
        can_publish.assert_awaited_once_with(
            session,
            publisher_id="user-1",
            task_digest=fork.digest,
            extra_origins=(target.digest,),
        )
    elif prior == "previous":
        can_publish.assert_awaited_once_with(
            session, publisher_id="user-1", task_digest=fork.digest
        )
    else:
        can_publish.assert_not_awaited()
