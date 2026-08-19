#!/bin/bash
# rewardkit and ge-criteria are preinstalled in the platform verifier image.
#
# The one addition: unpack the collected archive first. A separate verifier sees
# only copied artifacts, and this task's artifact is a snapshot of the agent's
# whole world -- which is what makes the MCP state roots gradeable at all.
#
# Harbor re-materializes each declared artifact at its **original source path**
# inside the verifier (`artifact_handler.upload_artifacts`), not in the
# workspace -- so this reads /tmp and unpacks into /app, where rewardkit's
# criteria resolve their relative paths.
set -euo pipefail
ARCHIVE=/tmp/ge_final.tar.gz
[ -s "$ARCHIVE" ] || { echo "no collected archive at $ARCHIVE" >&2; exit 1; }
tar xzf "$ARCHIVE" -C /app
cd /app
exec ge-rewardkit /tests
