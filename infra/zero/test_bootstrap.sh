#!/usr/bin/env bash
# Execute the publication/grant bootstrap against real GE schemas in a disposable local database.
set -euo pipefail
readonly root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly database="ge_test_zero_bootstrap_${$}"
export PGPASSWORD=ge
createdb -h 127.0.0.1 -U ge "$database"
# Remove only the database successfully created by this invocation.
cleanup() { dropdb --force -h 127.0.0.1 -U ge "$database"; }
trap cleanup EXIT
GE_ZERO_TEST_DATABASE="$database" uv run --project "$root" python - <<'PY'
import asyncio
import os
from sqlalchemy.ext.asyncio import create_async_engine
from ge_api.db.base import Base
import ge_api.db.tables  # noqa: F401


async def create_schema() -> None:
    """Build the same GE table definitions consumed by the publication."""
    engine = create_async_engine(f"postgresql+asyncpg://ge:ge@127.0.0.1:5432/{os.environ['GE_ZERO_TEST_DATABASE']}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()


asyncio.run(create_schema())
PY
# Keep the test role, replication flag and publication inside a rolled-back transaction.
{
  echo 'BEGIN;'
  echo 'CREATE ROLE ge_zero_bootstrap_test NOLOGIN;'
  uv run --project "$root" python - "$root/infra/zero/bootstrap.py" "$database" <<'PYTHON'
import runpy
import sys

render = runpy.run_path(sys.argv[1])["bootstrap_sql"]
print("\n".join(line for line in render("ge_zero_bootstrap_test", sys.argv[2]).splitlines() if line not in {"BEGIN;", "COMMIT;"}))
PYTHON
  cat <<'SQL'
DO $$
DECLARE names text[];
BEGIN
 SELECT array_agg(tablename::text ORDER BY tablename) INTO names
 FROM pg_publication_tables WHERE pubname='ge_zero_display';
 IF names <> ARRAY['job_submissions','run_groups','sync_authorization_epoch','sync_read_grants','task_display_projections','tasks','trial_display_projections','trials','users'] THEN
  RAISE EXCEPTION 'Unexpected publication tables: %', names;
 END IF;
 IF EXISTS (SELECT 1 FROM pg_publication_tables WHERE pubname='ge_zero_display'
  AND attnames::text[] && ARRAY['harbor_payload','harbor_job_config','launch_request','credentials','content']) THEN
  RAISE EXCEPTION 'Sensitive payload column was published';
 END IF;
 IF has_column_privilege('ge_zero_bootstrap_test','trials','harbor_payload','SELECT')
  OR has_column_privilege('ge_zero_bootstrap_test','job_submissions','harbor_job_config','SELECT')
  OR has_column_privilege('ge_zero_bootstrap_test','users','email','SELECT') THEN
  RAISE EXCEPTION 'Sensitive payload column was granted';
 END IF;
END $$;
ROLLBACK;
SQL
} | psql -h 127.0.0.1 -U ge -d "$database" -v ON_ERROR_STOP=1 -v zero_user=ge_zero_bootstrap_test -v database_name="$database"
