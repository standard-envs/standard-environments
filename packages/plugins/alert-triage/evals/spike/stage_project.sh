#!/bin/bash
# Stage the triage graph with the ge_core files it reads (linear_shapes, sensitive-key-policy.json), where job-real-both.yaml reads it.
set -euo pipefail
dest=.review/spike-project
rm -rf "$dest" && mkdir -p "$dest/ge_core"
cp -R packages/plugins/alert-triage/src/graph/. "$dest/"
cp packages/ge-core/src/ge_core/__init__.py packages/ge-core/src/ge_core/linear_shapes.py packages/ge-core/src/ge_core/sensitive-key-policy.json "$dest/ge_core/"
