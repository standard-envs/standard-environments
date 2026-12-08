"""What a shared organization's members may read and launch, as SQL predicates."""

from __future__ import annotations

from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CustomBenchmark, Task, TaskShare
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services import custom_benchmark_keys
from ge_api.services.benchmark_access import (
    benchmark_access,
    launch_access,
    may_launch,
)
from ge_api.services.organization_access import own_organizations
from ge_api.services.task_access import runnable_to, shared_task, visible_to
from ge_api.services.user_permissions import permission_sql
from ge_core.ports.identity import Principal, Role

MEMBER = Principal(user_id="member-1", role=Role.CONTRIBUTOR)

#: The organizations that open anything to `MEMBER`: shared ones it is in now.
OWN = (
    "(SELECT organization_members.organization_id FROM organization_members "
    "WHERE organization_members.user_id = 'member-1' "
    "AND (EXISTS (SELECT * FROM organizations "
    "WHERE organizations.organization_id = organization_members.organization_id "
    "AND organizations.kind = 'shared')))"
)
MEMBER_TASK = (
    f"tasks.organization_id IN {OWN} "
    f"AND tasks.generated_origin IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}'"
)
MEMBER_BENCHMARK = (
    f"custom_benchmarks.organization_id IN {OWN} "
    "AND custom_benchmarks.archived_at IS NULL "
    "AND custom_benchmarks.deletion_started_at IS NULL"
)


def _compile(clause: Any) -> str:
    """Compile a SQLAlchemy expression with PostgreSQL literal binds."""
    compiled = clause.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.LAB])
@pytest.mark.parametrize("access", [visible_to, runnable_to])
def test_a_member_reads_and_runs_the_organizations_approved_tasks(
    access: Any, role: Role
) -> None:
    """Reading and running open a shared organization's task by its own row, and never
    one awaiting security review."""
    clause = access(Principal(user_id="member-1", role=role))

    assert MEMBER_TASK in [_compile(part) for part in clause.clauses]


def test_membership_opens_no_task_to_a_visitor_or_for_editing() -> None:
    """A visitor belongs to no organization, and editing needs an Edit share."""
    assert "organization" not in _compile(visible_to(None))
    assert "organization" not in _compile(shared_task(MEMBER, edit=True))


def test_a_member_reads_and_launches_the_organizations_live_benchmarks() -> None:
    """Reading and launching open a live benchmark of the member's own shared
    organization; editing does not."""
    read = [_compile(part) for part in benchmark_access(MEMBER).clauses]
    launch = [_compile(part) for part in launch_access(MEMBER).clauses]

    assert MEMBER_BENCHMARK in read
    assert MEMBER_BENCHMARK in launch
    assert "organization" not in _compile(benchmark_access(MEMBER, edit=True))


@pytest.mark.parametrize(
    ("visibility", "can_edit", "member", "granted"),
    [
        ("private", False, True, True),
        ("private", True, False, True),
        ("public", False, False, True),
        ("private", False, False, False),
    ],
)
def test_one_loaded_benchmark_launches_for_editors_members_and_publication(
    visibility: str, can_edit: bool, member: bool, granted: bool
) -> None:
    """Any one of Edit access, membership or publication grants the launch."""
    held = CustomBenchmark(visibility=visibility)

    assert may_launch(held, can_edit=can_edit, member=member) is granted


def test_own_organizations_follow_a_viewer_named_by_a_column() -> None:
    """Stored facts name the viewer by a column, which the lookup must not select."""
    clause = sa.select(Task.task_id).where(
        Task.organization_id.in_(own_organizations(TaskShare.user_id)),
        TaskShare.task_id == Task.task_id,
    )

    held = _compile(clause)
    assert "FROM organization_members WHERE" in held
    assert "organization_members.user_id = task_shares.user_id" in held


def test_an_account_holds_a_key_for_each_shared_organization_it_is_in() -> None:
    """Accounts that are no operators hold the member key, and joining or leaving a
    shared organization rewrites it; an operator's list needs none."""
    keys = " ".join(permission_sql()[0].split())
    operator, others = keys.split("THEN ARRAY[]::text[] ELSE ARRAY['bench:open']", 1)

    assert (
        "ARRAY(SELECT 'org_member:' || m.organization_id FROM organization_members m "
        "JOIN organizations o ON o.organization_id = m.organization_id "
        "WHERE m.user_id = u.user_id AND o.kind = 'shared' ORDER BY 1)"
    ) in others
    assert "org_member:" not in operator
    joins = next(
        " ".join(statement.split())
        for statement in permission_sql()
        if statement.startswith("CREATE FUNCTION user_permissions_organization_members")
    )
    assert (
        "CROSS JOIN LATERAL (SELECT r.user_id FROM organizations o "
        "WHERE o.organization_id = r.organization_id AND o.kind = 'shared')"
    ) in joins
    for event in ("insert", "delete", "update"):
        assert any(
            f"CREATE TRIGGER user_permissions_{event} AFTER {event.upper()} "
            "ON organization_members" in " ".join(statement.split())
            for statement in permission_sql()
        )


def test_a_live_benchmark_carries_its_shared_organizations_key() -> None:
    """The stored key says what `member_benchmark` does: shared and live."""
    rows = " ".join(custom_benchmark_keys.custom_benchmark_key_sql()[0].split())

    assert (
        "UNION SELECT 'org_member:' || o.organization_id FROM organizations o "
        "WHERE o.organization_id = b.organization_id AND o.kind = 'shared' "
        "AND b.archived_at IS NULL AND b.deletion_started_at IS NULL ) held(key)"
    ) in rows
