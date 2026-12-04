#!/bin/sh
# Run trusted test tooling with only loopback sockets and disposable writes.
set -eu

if [ "$#" -lt 7 ] || [ "$(uname -s)" != Darwin ]; then
    printf '%s\n' 'Usage on macOS: run-isolated.sh SCRATCH VENV PYTHON_RUNTIME TTS_SRC XTERM_JS XTERM_CSS COMMAND [ARG ...]' >&2
    exit 2
fi

scratch=$(cd "$1" && pwd -P)
user_home=$(cd ~ && pwd -P)
scratch_root=$(cd "$user_home/.cache/ge-trace-studio" && pwd -P)
case "$scratch" in
    "$scratch_root"/*) ;;
    *) printf '%s\n' 'Use a dedicated scratch directory beneath ~/.cache/ge-trace-studio/.' >&2; exit 2 ;;
esac
python_env=$(cd "$2" && pwd -P)
python_runtime=$(cd "$3" && pwd -P)
for trusted_runtime in "$python_env" "$python_runtime"; do
    case "$trusted_runtime" in
        "$scratch_root"|"$scratch_root"/*)
            printf '%s\n' 'Use a trusted Python environment and runtime outside the writable run tree.' >&2
            exit 2 ;;
    esac
done
workspace=$(git rev-parse --show-toplevel)
worktrees=$(dirname "$workspace")
repository=$(dirname "$worktrees")
# Resolve inputs before sandbox startup; never import from any prior scratch run.
trusted_path() {
    env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$workspace" \
        "$python_env/bin/python" -c '
import sys
from pathlib import Path
from scripts.trace_studio_spike.local import _trusted_path
print(_trusted_path(Path(sys.argv[1]), Path(sys.argv[2]), package=sys.argv[3] == "tts"))
' "$1" "$scratch_root" "$2"
}
tts_src=$(trusted_path "$4" tts)
xterm_js=$(trusted_path "$5" asset)
xterm_css=$(trusted_path "$6" asset)
shift 6
# realpath needs only metadata for these selected inputs' ancestor directories.
trusted_metadata=$(env -i PATH=/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$workspace" \
    "$python_env/bin/python" -c '
import sys
from pathlib import Path
from scripts.trace_studio_spike.local import _sandbox_metadata
print(_sandbox_metadata(tuple(Path(value) for value in sys.argv[1:])))
' "$tts_src" "$xterm_js" "$xterm_css")
sandbox_profile=$(cat "$workspace/scripts/trace_studio_spike/loopback.sb")
sandbox_profile="$sandbox_profile
$trusted_metadata"

umask 077
mkdir -p "$scratch/home" "$scratch/tmp"
# Check the TCP range and print the canonical decimal spelling for the sandbox.
fixture_port() {
    case "$1" in
        ''|*[!0-9]*) ;;
        *)
            if [ "$1" -ge 1 ] 2>/dev/null && [ "$1" -le 65535 ] 2>/dev/null; then
                leading_zeroes=${1%%[!0]*}
                printf '%s\n' "${1#"$leading_zeroes"}"
                return
            fi
            ;;
    esac
    printf '%s\n' 'Fixture ports must be decimal numbers from 1 to 65535.' >&2
    return 2
}
app_port=$(fixture_port "${TRACE_SPIKE_APP_PORT:-56730}")
relay_port=$(fixture_port "${TRACE_SPIKE_RELAY_PORT:-56731}")
dashboard_port=$(fixture_port "${TRACE_SPIKE_DASHBOARD_PORT:-56732}")
exec env -i HOME="$scratch/home" TMPDIR="$scratch/tmp" PATH=/opt/homebrew/bin:/usr/bin:/bin \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$workspace:$workspace/packages/ge-core/src:$tts_src" \
    TRACE_SPIKE_SCRATCH_ROOT="$scratch_root" \
    TRACE_SPIKE_APP_PORT="$app_port" TRACE_SPIKE_RELAY_PORT="$relay_port" TRACE_SPIKE_DASHBOARD_PORT="$dashboard_port" \
    /usr/bin/sandbox-exec -p "$sandbox_profile" \
    -D "SCRATCH=$scratch" -D "USER_HOME=$user_home" -D "WORKTREE=$workspace" \
    -D "PYTHON_ENV=$python_env" -D "PYTHON_RUNTIME=$python_runtime" \
    -D "TTS_PACKAGE=$tts_src/trace_to_skill" -D "TTS_SRC=$tts_src" \
    -D "XTERM_JS=$xterm_js" -D "XTERM_CSS=$xterm_css" \
    -D "PROJECTS=$(dirname "$repository")" -D "REPOSITORY=$repository" -D "WORKTREES=$worktrees" \
    -D "SCRATCH_CACHE=$user_home/.cache" -D "SCRATCH_PARENT=$scratch_root" \
    -D "APP_SOCKET=localhost:$app_port" -D "RELAY_SOCKET=localhost:$relay_port" \
    -D "DASHBOARD_SOCKET=localhost:$dashboard_port" \
    "$@"
