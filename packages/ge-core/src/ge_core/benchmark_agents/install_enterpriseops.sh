#!/bin/sh
# Image-build recipe; requires git, uv, and Python 3.13.13.
set -eu
revision=271f2c357f763376997dfd16807fcde2474ae41b
runtime=/opt/ge-agents/enterpriseops
recipe_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
test ! -e "$runtime/source"
mkdir -p "$runtime/source"
git -C "$runtime/source" init
git -C "$runtime/source" remote add origin https://github.com/ServiceNow/EnterpriseOps-Gym.git
git -C "$runtime/source" fetch --depth 1 origin "$revision"
git -C "$runtime/source" sparse-checkout set benchmark orchestrators
git -C "$runtime/source" checkout --detach FETCH_HEAD
test "$(git -C "$runtime/source" rev-parse HEAD)" = "$revision"
uv venv --python 3.13.13 "$runtime/.venv"
uv pip sync --python "$runtime/.venv/bin/python" "$recipe_dir/enterpriseops_requirements.txt"
PYTHONPATH="$runtime/source" "$runtime/.venv/bin/python" -c 'from benchmark.executor import BenchmarkExecutor; from orchestrators.react import ReactOrchestrator; from orchestrators.planner_react import PlannerReactOrchestrator; from orchestrators.decomposing_planner import DecomposingPlannerOrchestrator'
printf '%s\n' "$revision" > "$runtime/REVISION"
