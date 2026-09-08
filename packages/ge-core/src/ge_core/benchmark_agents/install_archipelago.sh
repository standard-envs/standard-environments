#!/bin/sh
# Image-build recipe. Run with sh; requires git, uv and Python 3.13.
# Keep the upstream Harbor 0.20 environment isolated from GE's worker Harbor.
set -eu
revision=5782671c5bfefb154fd13210b21705feb29e38f0
runtime=/opt/ge-agents/archipelago
test ! -e "$runtime/source"
mkdir -p "$runtime/source"
git -C "$runtime/source" init
git -C "$runtime/source" remote add origin https://github.com/Mercor-Intelligence/archipelago.git
git -C "$runtime/source" fetch --depth 1 origin "$revision"
git -C "$runtime/source" sparse-checkout set agents
git -C "$runtime/source" checkout --detach FETCH_HEAD
test "$(git -C "$runtime/source" rev-parse HEAD)" = "$revision"
uv sync --project "$runtime/source/agents" --python 3.13 --frozen --no-dev
# Upstream setuptools lists only runner, so source must remain on PYTHONPATH.
PYTHONPATH="$runtime/source/agents" "$runtime/source/agents/.venv/bin/python" -c 'import importlib; [importlib.import_module("runner.agents." + name + ".main") for name in ("loop_agent", "loop_truncated_tools_agent", "react_toolbelt_agent", "singleshot_agent", "responses_agent")]'
printf '%s\n' "$revision" > "$runtime/REVISION"
