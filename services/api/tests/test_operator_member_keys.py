"""An operator's shared membership grants no benchmark keys."""

from ge_api.services.run_visibility import OPEN_BENCHMARK_KEY
from ge_api.services.user_permissions import permission_sql


def test_only_benchmark_keys_are_skipped_for_operators() -> None:
    """The membership lookup still requires an active, undeleted account."""
    sql = " ".join(permission_sql()[0].split())
    assert (
        "CASE WHEN NOT u.is_active OR EXISTS ( SELECT 1 FROM identities i "
        "JOIN identity_deletions d ON d.provider = i.provider "
        "AND d.subject = i.subject WHERE i.user_id = u.user_id "
        ") THEN ARRAY[]::text[] ELSE CASE u.role"
    ) in sql
    before, grants = sql.split(
        "CASE WHEN u.role IN ('admin', 'dev') THEN ARRAY[]::text[] ELSE "
    )
    benchmarks, shared = grants.split(" END || ")
    for key in (OPEN_BENCHMARK_KEY, "bench_owner:", "bench:", "bench_edit:"):
        assert f"'{key}'" in benchmarks
        assert f"'{key}'" not in before + shared
    assert shared.startswith("ARRAY(SELECT 'org_member:' || m.organization_id ")
