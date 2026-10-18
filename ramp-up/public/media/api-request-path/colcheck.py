"""Tiny helper for the demo: does job_submissions.rampup_note exist in the DB?"""

import psycopg

c = psycopg.connect("postgresql://ge:ge@127.0.0.1:62754/ge_test_rampup_apipath")
rev = c.execute("select version_num from alembic_version").fetchone()[0]
col = c.execute(
    "select column_name, data_type, is_nullable from information_schema.columns "
    "where table_name='job_submissions' and column_name='rampup_note'"
).fetchall()
print(
    f"alembic_version = {rev}\njob_submissions.rampup_note -> {col or 'NO SUCH COLUMN'}"
)
