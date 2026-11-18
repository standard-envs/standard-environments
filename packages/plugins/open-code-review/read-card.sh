#!/usr/bin/env bash
# Reads the Open Code Review card for one pull request and readies the job for the review step.
# Run by .github/workflows/open-code-review.yml here and by action.yml in other repositories.
#
#   read-card.sh TOOL
#
# TOOL is a copy of packages/plugins outside the workspace (the Open Code Review action checks the
# workspace out afresh) holding at least code-review/src and open-code-review. Needs SE_API_KEY,
# CR_API_URL and CR_PR. Writes `off=true`, or the pick's `model`, to GITHUB_OUTPUT, and the pick's
# variables and the session command to GITHUB_ENV.
set -euo pipefail
tool=$1 order="$RUNNER_TEMP/open-code-review-order"
mkdir -p "$order"
# The row's install runs outside the checkout, as code-review's does.
cd "$tool"
# Review (PR 1816): a sign-in goes under the runner's own HOME, where the session's CLI reads it,
# as the earlier `Sign in Codex` step wrote it; the runner ends with the job.
PYTHONPATH="$tool/code-review/src" python3 -P -m review_core.ci.order \
  --api-url "$CR_API_URL" --plugin open-code-review --home "$HOME" \
  --env-file "$order/run.env" --out "$order/order.json" \
  --repo "$GITHUB_REPOSITORY" --pr "$CR_PR"
fact() {
  python3 -P -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' \
    "$order/order.json" "$1"
}
if [ "$(fact status)" = off ]; then echo "off=true" >> "$GITHUB_OUTPUT"; exit 0; fi
install=$(fact install)
if [ -n "$install" ]; then env -u SE_API_KEY bash -ec "$install"; fi
# The session is a later step's child, so the pick's variables go to the job.
cat "$order/run.env" >> "$GITHUB_ENV" && rm -f "$order/run.env"
echo "OCR_AGENT_CLI_COMMAND=$(python3 -P open-code-review/agent_cli.py "$order/order.json")" >> "$GITHUB_ENV"
echo "model=$(fact model)" >> "$GITHUB_OUTPUT"
