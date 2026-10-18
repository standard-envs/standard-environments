#!/bin/bash
set -o pipefail
# Real session: write + verify an Alembic revision against a local scratch DB.
# Nothing is written inside the workspace; the scratch revision lives in ./scratch/versions.
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="C:/Users/Froredion/Documents/GitHub/general-environments/services/worker/src"
export GE_API_DATABASE_URL=postgresql+asyncpg://ge:ge@127.0.0.1:62754/ge_test_rampup_apipath
PY=/c/Users/Froredion/Documents/GitHub/general-environments/.venv/Scripts/python.exe
AL="$PY -m alembic -c scratch/alembic.ini"
run() { echo; echo "\$ ${*//C:\/Users\/Froredion\/Documents\/GitHub\/general-environments\/.venv\/Scripts\/python.exe/python}"; eval "$@" 2>&1 | grep -v "Context impl\|Will assume\|setting up autogenerate\|UserWarning\|util.warn\|SAWarning\|context.run_migrations"; }
cd "$(dirname "$0")"
run "$AL heads"
run "$AL current"
run "grep ALEMBIC_HEAD C:/Users/Froredion/Documents/GitHub/general-environments/services/api/src/ge_api/db/schema_revision.py"
run "$AL upgrade b7e1a6c93f20:c0ffee000001 --sql"
run "$PY colcheck.py"
run "$AL upgrade head"
run "$PY colcheck.py"
run "$AL heads"
run "$PY gatecheck.py"
run "$AL check"
run "$AL downgrade -1"
run "$PY colcheck.py"
run "(cd C:/Users/Froredion/Documents/GitHub/general-environments/services/api && $PY -m alembic -c alembic.ini check)"
run "$PY gatecheck.py"