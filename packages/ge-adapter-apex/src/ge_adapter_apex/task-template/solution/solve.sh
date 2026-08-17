#!/bin/bash
# Oracle solution. Harbor copies the whole solution/ directory to /solution,
# so the expert reference lands here verbatim — no heredoc quoting to get wrong.
set -euo pipefail

mkdir -p /app/outputs

# The expert's written answer.
cp /solution/response.md /app/response.md

# Expert-authored deliverable files, when the task produces any.
if [ -d /solution/outputs ]; then
    cp -a /solution/outputs/. /app/outputs/
fi

echo "oracle: wrote /app/response.md ($(wc -c < /app/response.md) bytes)"
ls -la /app/outputs
