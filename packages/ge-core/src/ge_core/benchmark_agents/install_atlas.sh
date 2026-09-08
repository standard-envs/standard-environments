#!/bin/sh
# Image-build recipe; requires git, uv, Python 3.13.13, Node 26.7.0 and npm 11.19.0.
set -eu
revision=f24ba3fb0bfa484c86acb28431fad6d7282455f9
runtime=/opt/ge-agents/mcp-atlas
test "$(node --version)" = v26.7.0
test "$(npm --version)" = 11.19.0
test ! -e "$runtime/source"
mkdir -p "$runtime/source"
git -C "$runtime/source" init
git -C "$runtime/source" remote add origin https://github.com/scaleapi/mcp-atlas.git
git -C "$runtime/source" fetch --depth 1 origin "$revision"
git -C "$runtime/source" sparse-checkout set services/agent-harness
git -C "$runtime/source" checkout --detach FETCH_HEAD
test "$(git -C "$runtime/source" rev-parse HEAD)" = "$revision"
uv venv --python 3.13.13 "$runtime/.venv"
cd "$runtime/source/services/agent-harness"
npm ci --ignore-scripts
npm run build
test -f dist/index.js
printf '%s\n' "$revision" > "$runtime/REVISION"
