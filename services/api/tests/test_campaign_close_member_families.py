"""A close reads its members' families through one array bind, so a benchmark of any
size stays under the driver's limit on bound values."""

from uuid import uuid4

from test_campaign_close_lock_order import _statements
from test_campaigns_convert_api import _convert_private_member

from ge_api.db.tables import Task
from ge_api.services.custom_benchmarks import _member_families


async def test_the_families_of_many_members_are_read_with_one_bound_array(
    client, session, users, fake_catalogs
) -> None:
    """Three ids reach the database as one array value, never one value per id, since
    a benchmark holds up to 100,000 members and asyncpg binds at most 32,767."""
    _, member, _ = await _convert_private_member(client, session, fake_catalogs)
    task = await session.get(Task, member)
    ids = [member, uuid4(), uuid4()]

    with _statements(session) as seen:
        families = await _member_families(session, ids)

    reads = [p for statement, p in seen if " FROM tasks " in f"{statement} "]
    assert [len(p) for p in reads] == [1]
    assert sorted(reads[0][0]) == sorted(ids)
    assert families == {member: (task.org, task.name)}
