#!/bin/sh
# Run trusted test tooling with only loopback sockets and disposable writes.
set -eu

if [ "$#" -lt 5 ] || [ "$(uname -s)" != Darwin ]; then
    printf '%s\n' 'Usage on macOS: run-isolated.sh SCRATCH VENV PYTHON_RUNTIME TTS_SRC COMMAND [ARG ...]' >&2
    exit 2
fi

scratch=$(cd "$1" && pwd -P)
user_home=$(cd ~ && pwd -P)
case "$scratch" in
    "$user_home"/.cache/ge-trace-studio/*) ;;
    *) printf '%s\n' 'Use a dedicated scratch directory beneath ~/.cache/ge-trace-studio/.' >&2; exit 2 ;;
esac
python_env=$(cd "$2" && pwd -P)
python_runtime=$(cd "$3" && pwd -P)
tts_src=$(cd "$4" && pwd -P)
shift 4
workspace=$(git rev-parse --show-toplevel)
worktrees=$(dirname "$workspace")
repository=$(dirname "$worktrees")
case "$tts_src" in
    "$scratch"/*) ;;
    *) printf '%s\n' 'Stage the local TTS source inside the scratch directory.' >&2; exit 2 ;;
esac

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
    TRACE_SPIKE_APP_PORT="$app_port" TRACE_SPIKE_RELAY_PORT="$relay_port" TRACE_SPIKE_DASHBOARD_PORT="$dashboard_port" \
    /usr/bin/sandbox-exec -f "$workspace/scripts/trace_studio_spike/loopback.sb" \
    -D "SCRATCH=$scratch" -D "USER_HOME=$user_home" -D "WORKTREE=$workspace" \
    -D "PYTHON_ENV=$python_env" -D "PYTHON_RUNTIME=$python_runtime" \
    -D "PROJECTS=$(dirname "$repository")" -D "REPOSITORY=$repository" -D "WORKTREES=$worktrees" \
    -D "SCRATCH_CACHE=$user_home/.cache" -D "SCRATCH_PARENT=$(dirname "$scratch")" \
    -D "APP_SOCKET=localhost:$app_port" -D "RELAY_SOCKET=localhost:$relay_port" \
    -D "DASHBOARD_SOCKET=localhost:$dashboard_port" \
    "$@"
