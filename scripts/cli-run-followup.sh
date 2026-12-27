#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
CATALOG_ROOT=${GE_CLI_RUN_FOLLOWUP_CATALOG_ROOT:-/mnt/HDD14TB/datasets/harbor-datasets}
JOBS_ROOT=${GE_CLI_RUN_FOLLOWUP_JOBS_ROOT:-/mnt/HDD14TB/datasets/jobs}
REPORT_DIR=${GE_CLI_RUN_FOLLOWUP_REPORT_DIR:-/mnt/HDD14TB/datasets/reports/cli-run-followup}
CONCURRENCY=${GE_CLI_RUN_FOLLOWUP_CONCURRENCY:-3}
UV_BIN=${GE_CLI_RUN_FOLLOWUP_UV_BIN:-/home/dave/.local/bin/uv}

if [[ -n "${GE_CLI_RUN_FOLLOWUP_REPORT_PATH:-}" ]]; then
  REPORT_PATH=$GE_CLI_RUN_FOLLOWUP_REPORT_PATH
  REPORT_DIR=$(dirname -- "$REPORT_PATH")
else
  STAMP=$(date -u +%Y%m%dT%H%M%SZ)
  REPORT_PATH="$REPORT_DIR/$STAMP.json"
fi

mkdir -p "$REPORT_DIR"

set +e
"$UV_BIN" run --project "$REPO_ROOT/services/api" ge-ingest cli-runs \
  "$CATALOG_ROOT" \
  --jobs-root "$JOBS_ROOT" \
  --as-user dev-admin \
  --follow-up \
  --apply \
  --concurrency "$CONCURRENCY" \
  --report "$REPORT_PATH"
STATUS=$?
set -e

if [[ -f "$REPORT_PATH" ]]; then
  ln -sfn "$(basename -- "$REPORT_PATH")" "$REPORT_DIR/latest.json"
fi

exit "$STATUS"
