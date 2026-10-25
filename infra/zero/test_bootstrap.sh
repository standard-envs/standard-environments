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
import os
from sqlalchemy.engine import make_url
from ge_api.testing import migrate_test_database

migrate_test_database(make_url(f"postgresql+asyncpg://ge:ge@127.0.0.1:{os.environ.get('PGPORT', '5432')}/{os.environ['GE_ZERO_TEST_DATABASE']}"))

PY
# Keep the test role, replication flag and publication inside a rolled-back transaction.
# GE_ZERO_TEST_ADMIN_USER can name an existing administrator when ge lacks CREATEROLE.
{
  echo 'BEGIN;'
  echo 'CREATE ROLE ge_zero_bootstrap_test NOLOGIN;'
  uv run --project "$root" python - "$root/infra/zero/bootstrap.py" "$database" <<'PYTHON'
import json
import runpy
import sys

render = runpy.run_path(sys.argv[1])["bootstrap_sql"]
print("\n".join(line for line in render("ge_zero_bootstrap_test", sys.argv[2]).splitlines() if line not in {"BEGIN;", "COMMIT;"}))
tables = [item["table"] for item in json.load(open(sys.argv[1].replace("infra/zero/bootstrap.py", "services/zero/publication.json")))["tables"]]
print("CREATE TEMP TABLE expected_publication(name text);")
print("INSERT INTO expected_publication VALUES " + ",".join(f"('{table}')" for table in tables) + ";")
PYTHON
  cat <<'SQL'
DO $$
DECLARE names text[]; active boolean; comparison_columns text[];
 expected_comparison_columns CONSTANT text[] := ARRAY[
  'authorization_epoch','benchmark_id','document','generation','published_generation',
  'request_key','snapshot_id','source_version','state','updated_at','user_id'];
BEGIN
 SELECT array_agg(tablename::text ORDER BY tablename) INTO names
 FROM pg_publication_tables WHERE pubname='ge_zero_display';
 SELECT enabled INTO active FROM sync_authorization_epoch WHERE id=1;
 IF active IS DISTINCT FROM true THEN
  RAISE EXCEPTION 'Authorization invalidation was not activated';
 END IF;
 IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='sync_authorization_update' AND NOT tgisinternal) THEN
  RAISE EXCEPTION 'Authorization statement triggers were not installed';
 END IF;
 IF names IS DISTINCT FROM (SELECT array_agg(name ORDER BY name) FROM expected_publication) THEN
  RAISE EXCEPTION 'Unexpected publication tables: %', names;
 END IF;
 SELECT array_agg(column_name ORDER BY column_name) INTO comparison_columns
 FROM pg_publication_tables p, unnest(p.attnames::text[]) AS columns(column_name)
 WHERE p.pubname='ge_zero_display' AND p.tablename='comparison_reads';
 IF comparison_columns IS DISTINCT FROM expected_comparison_columns THEN
  RAISE EXCEPTION 'Unexpected comparison publication columns: %', comparison_columns;
 END IF;
 SELECT array_agg(attname::text ORDER BY attname::text) INTO comparison_columns
 FROM pg_attribute WHERE attrelid='comparison_reads'::regclass
  AND attnum > 0 AND NOT attisdropped
  AND has_column_privilege('ge_zero_bootstrap_test','comparison_reads',attname::text,'SELECT');
 IF comparison_columns IS DISTINCT FROM expected_comparison_columns THEN
  RAISE EXCEPTION 'Unexpected comparison SELECT grants: %', comparison_columns;
 END IF;
 IF EXISTS (SELECT 1 FROM pg_publication_tables WHERE pubname='ge_zero_display'
  AND attnames::text[] && ARRAY['harbor_payload','harbor_job_config','launch_request','credentials','content']) THEN
  RAISE EXCEPTION 'Sensitive payload column was published';
 END IF;
 IF has_function_privilege('ge_zero_bootstrap_test','set_sync_authorization_enabled(boolean)','EXECUTE') THEN
  RAISE EXCEPTION 'Runtime role can change database authorization activation';
 END IF;
 IF has_column_privilege('ge_zero_bootstrap_test','trials','harbor_payload','SELECT')
  OR has_column_privilege('ge_zero_bootstrap_test','job_submissions','harbor_job_config','SELECT')
  OR has_column_privilege('ge_zero_bootstrap_test','users','email','SELECT') THEN
  RAISE EXCEPTION 'Sensitive payload column was granted';
 END IF;
END $$;
ROLLBACK;
SQL
} | psql -h 127.0.0.1 -U "${GE_ZERO_TEST_ADMIN_USER:-ge}" -d "$database" -v ON_ERROR_STOP=1 -v zero_user=ge_zero_bootstrap_test -v database_name="$database"
