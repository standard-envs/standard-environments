"""Pin the defaults and profile gate for a newly signed-in account."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from ge_api import deps
from ge_api.services import identity
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Principal, Role


async def test_new_identity_is_a_contributor_with_a_personal_organization(monkeypatch):
    """A new WorkOS subject gets the minimum role and its own organization."""
    user = SimpleNamespace(user_id="new-account")
    result = MagicMock()
    result.scalar_one_or_none.return_value = user
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    session.flush = AsyncMock()
    personal = AsyncMock()
    profile = AsyncMock()
    monkeypatch.setattr(identity, "ensure_personal_organization", personal)
    monkeypatch.setattr(identity, "ensure_account_profile", profile)

    assert (
        await identity._create_identity(session, "oidc:issuer:client", "subject", None)
        is user
    )

    statement = session.execute.await_args.args[0]
    assert Role.CONTRIBUTOR in statement.compile().params.values()
    new_identity, contributor = session.add_all.call_args.args[0]
    assert (new_identity.provider, new_identity.subject, new_identity.user_id) == (
        "oidc:issuer:client",
        "subject",
        "new-account",
    )
    assert (contributor.user_id, contributor.status) == (
        "new-account",
        ContributorStatus.QUALIFYING,
    )
    personal.assert_awaited_once_with(session, "new-account")
    profile.assert_awaited_once_with(session, "new-account", onboarding_pending=True)


def test_nameless_contributor_can_read_but_cannot_write(monkeypatch):
    """An incomplete WorkOS profile can read but cannot submit a run."""
    monkeypatch.setattr(
        deps,
        "get_services",
        lambda request: SimpleNamespace(
            settings=SimpleNamespace(identity=SimpleNamespace(backend="oidc"))
        ),
    )
    principal = Principal(
        user_id="new-account", role=Role.CONTRIBUTOR, profile_complete=False
    )
    request = SimpleNamespace(method="GET", url=SimpleNamespace(path="/runs"))
    deps.require_complete_profile(cast(Request, request), principal)
    request.method = "POST"
    with pytest.raises(HTTPException) as denied:
        deps.require_complete_profile(cast(Request, request), principal)
    assert denied.value.status_code == 403


def test_contributor_cannot_read_strangers_private_task(monkeypatch):
    """A private, unshared task stays private to its author."""
    import sqlalchemy as sa
    from sqlalchemy.orm.evaluator import _EvaluatorCompiler
    from sqlalchemy.sql import visitors
    from sqlalchemy.sql.selectable import Exists

    from ge_api.services import task_access
    from ge_core.models.review import ReviewState
    from ge_core.models.task import TaskVisibility

    class MockRowEvaluator(_EvaluatorCompiler):
        """Evaluate mapped columns against a plain mock row."""

        def visit_column(self, clause):
            """Read the mapped attribute from the supplied mock."""
            key = clause.key
            return lambda row: getattr(row, key)

    for name in ("shared_task", "public_member", "member_task", "returned_fork"):
        monkeypatch.setattr(task_access, name, lambda *args, **kwargs: sa.false())
    viewer = Principal(user_id="new-account", role=Role.CONTRIBUTOR)
    predicate = visitors.replacement_traverse(
        task_access.visible_to(viewer),
        {},
        cast(Any, lambda node: sa.false() if isinstance(node, Exists) else None),
    )
    readable = MockRowEvaluator().process(predicate)
    row = SimpleNamespace(
        contributor_id="another-user",
        visibility=TaskVisibility.PRIVATE,
        state=ReviewState.ACCEPTED,
    )
    assert readable(row) is False
    row.contributor_id = "new-account"
    assert readable(row) is True


def test_contributor_cannot_read_strangers_private_run(monkeypatch):
    """An unshared run on a private task stays private to its submitter."""
    import sqlalchemy as sa
    from sqlalchemy.orm.evaluator import _EvaluatorCompiler

    from ge_api.services import run_visibility

    class MockRowEvaluator(_EvaluatorCompiler):
        """Evaluate mapped columns against a plain mock row."""

        def visit_column(self, clause):
            """Read the mapped attribute from the supplied mock."""
            key = clause.key
            return lambda row: getattr(row, key)

    monkeypatch.setattr(run_visibility, "job_evidence_allowed", lambda *args: sa.true())
    for name in ("shared_job", "organization_run", "_public_task_runs"):
        monkeypatch.setattr(run_visibility, name, lambda *args, **kwargs: sa.false())
    viewer = Principal(user_id="new-account", role=Role.CONTRIBUTOR)
    readable = MockRowEvaluator().process(run_visibility.job_visible_to(viewer))
    row = SimpleNamespace(submitted_by="another-user")
    assert readable(row) is False
    row.submitted_by = "new-account"
    assert readable(row) is True
