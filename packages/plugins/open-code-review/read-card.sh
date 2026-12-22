#!/usr/bin/env bash
# `read-card.sh TOOL`: read the Open Code Review card into GITHUB_OUTPUT and GITHUB_ENV, from TOOL,
# a copy of packages/plugins outside the workspace; needs SE_API_KEY, CR_API_URL and CR_PR.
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
# Prints field $1 of the card's order, or nothing when the order leaves it unset.
fact() {
  python3 -P -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' \
    "$order/order.json" "$1"
}
if [ "$(fact status)" = off ]; then echo "off=true" >> "$GITHUB_OUTPUT"; exit 0; fi
install=$(fact install)
if [ -n "$install" ]; then env -u SE_API_KEY bash -ec "$install"; fi
# Built before the job gets anything: an empty command would fail only inside the fork's step.
session=$(python3 -P open-code-review/agent_cli.py "$order/order.json")
if [ -z "$session" ]; then
  rm -f "$order/run.env"
  echo "::error title=Open Code Review::the card's pick gave no session command" && exit 1
fi
# The logins as written, which keep-traces.sh blanks after the review even if a CLI refreshed one.
bash "$tool/open-code-review/keep-traces.sh" --logins
# Only the variables' names are written to disk; keep-traces.sh reads their values from the job's
# environment and blanks them in the traces it keeps.
cut -d= -f1 "$order/run.env" > "$order/env-names"
# The session is a later step's child, so the pick's variables go to the job.
cat "$order/run.env" >> "$GITHUB_ENV" && rm -f "$order/run.env"
echo "OCR_AGENT_CLI_COMMAND=$session" >> "$GITHUB_ENV"
echo "model=$(fact model)" >> "$GITHUB_OUTPUT"
at_once=$(python3 -P open-code-review/agent_cli.py "$order/order.json" sessions)
if [ -n "$at_once" ]; then echo "concurrency=$at_once" >> "$GITHUB_OUTPUT"; fi
