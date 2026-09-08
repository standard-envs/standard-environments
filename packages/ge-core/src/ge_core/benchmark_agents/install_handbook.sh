#!/bin/sh
# Run during a Handbook single-container image build, after its MCP proxy is
# staged. Requires curl, uv and Python 3.13. The host wrapper is vendored in GE.
set -eu
revision=86505865fefe4c0565298ec7380498beb87a9049
runtime=/app/openhands-runner
recipe_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$runtime"
curl --fail --location --proto '=https' --tlsv1.2 \
    "https://raw.githubusercontent.com/surge-ai/handbook/$revision/agent_harness/src/agent_harness/openhands_runner.py" \
    --output "$runtime/openhands_runner.py"
uv venv "$runtime/.venv" --python 3.13
# GE freezes the full resolution using upstream's SDK version and cutoff.
# The image digest binds installed artifact bytes and the Python toolchain.
uv pip sync --python "$runtime/.venv/bin/python" \
    "$recipe_dir/handbook-requirements.txt"
"$runtime/.venv/bin/python" -c 'import openhands.sdk; import runpy; runpy.run_path("/app/openhands-runner/openhands_runner.py", run_name="ge_import_probe")'
printf '%s\n' "$revision" > "$runtime/GE_REVISION"
