#!/bin/sh
# Run trusted test tooling with only loopback sockets and disposable writes.
set -eu

if [ "$#" -lt 6 ] || [ "$(uname -s)" != Darwin ]; then
    printf '%s\n' 'Usage on macOS: run-isolated.sh SCRATCH VENV PYTHON_RUNTIME BROWSER_CACHE TTS_SRC COMMAND [ARG ...]' >&2
    exit 2
fi

scratch=$(cd "$1" && pwd -P)
python_env=$(cd "$2" && pwd -P)
python_runtime=$(cd "$3" && pwd -P)
browser=$(cd "$4" && pwd -P)
tts_src=$(cd "$5" && pwd -P)
shift 5
workspace=$(git rev-parse --show-toplevel)
worktrees=$(dirname "$workspace")
repository=$(dirname "$worktrees")
user_home=$(cd ~ && pwd -P)
case "$tts_src" in
    "$scratch"/*) ;;
    *) printf '%s\n' 'Stage the local TTS source inside the scratch directory.' >&2; exit 2 ;;
esac

umask 077
mkdir -p "$scratch/home" "$scratch/tmp"
app_port=${TRACE_SPIKE_APP_PORT:-56730}
relay_port=${TRACE_SPIKE_RELAY_PORT:-56731}
dashboard_port=${TRACE_SPIKE_DASHBOARD_PORT:-56732}
for port in "$app_port" "$relay_port" "$dashboard_port"; do
    case "$port" in
        ""|0|*[!0-9]*) printf '%s\n' 'Fixture ports must be positive decimal numbers.' >&2; exit 2 ;;
    esac
done
user_processes=$(ps -u "$(id -un)" -o pid= | wc -l)
ulimit -u $((user_processes + 96))
ulimit -t 120
ulimit -n 256
ulimit -f 32768

exec env -i HOME="$scratch/home" TMPDIR="$scratch/tmp" PATH=/opt/homebrew/bin:/usr/bin:/bin \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$workspace:$workspace/packages/ge-core/src:$tts_src" \
    TRACE_SPIKE_APP_PORT="$app_port" TRACE_SPIKE_RELAY_PORT="$relay_port" TRACE_SPIKE_DASHBOARD_PORT="$dashboard_port" \
    /usr/bin/sandbox-exec -f "$workspace/scripts/trace_studio_spike/loopback.sb" \
    -D "SCRATCH=$scratch" -D "USER_HOME=$user_home" -D "WORKTREE=$workspace" \
    -D "PYTHON_ENV=$python_env" -D "PYTHON_RUNTIME=$python_runtime" -D "BROWSER=$browser" \
    -D "PROJECTS=$(dirname "$repository")" -D "REPOSITORY=$repository" -D "WORKTREES=$worktrees" \
    -D "SCRATCH_CACHE=$user_home/.cache" -D "SCRATCH_PARENT=$(dirname "$scratch")" \
    -D "USER_LIBRARY=$user_home/Library" -D "BROWSER_CACHE=$(dirname "$browser")" \
    -D "APP_SOCKET=localhost:$app_port" -D "RELAY_SOCKET=localhost:$relay_port" \
    -D "DASHBOARD_SOCKET=localhost:$dashboard_port" \
    "$@"
