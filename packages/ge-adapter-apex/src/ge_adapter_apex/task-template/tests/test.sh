#!/bin/bash
# Grades the APEX rubric with rewardkit. Emits /logs/verifier/reward.json with:
#   rubric      - weighted mean of the binary criteria  (APEX "Mean score")
#   mean_score  - same value, named for the upstream metric
#   reward      - 1.0 only if every criterion passed    (APEX "Pass@1")
set -uo pipefail

verifier_log_dir="/logs/verifier"
rewardkit_tests_dir="/tests"
rewardkit_workspace="/app"
codex_home="/root/.codex"
if [ "$#" -ne 0 ]; then
    if [ "$#" -ne 5 ] || [ "$1" != "--ge-test-paths" ]; then
        echo "invalid verifier invocation" >&2
        exit 1
    fi
    verifier_log_dir="$2"
    rewardkit_tests_dir="$3"
    rewardkit_workspace="$4"
    codex_home="$5"
    shift 5
fi
reward_file="${verifier_log_dir}/reward.json"

# These switches are deliberately created inside the verifier container, not
# declared in [verifier.env]. Harbor scrubs every captured artifact using the
# values of sensitive-looking declared env keys; publishing AUTH=1 there would
# corrupt every digit 1 in reward.json. Set them only when the corresponding
# subscription material exists, so an API-key judge is never silently forced
# onto an absent OAuth path.
if [ -n "${CODEX_AUTH_JSON:-}" ] || [ -n "${CODEX_AUTH_JSON_B64:-}" ] || \
   [ -n "${CODEX_ACCESS_TOKEN:-}" ]; then
    export REWARDKIT_FORCE_OAUTH=1
else
    unset REWARDKIT_FORCE_OAUTH
fi
if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
    export CLAUDE_FORCE_OAUTH=1
else
    unset CLAUDE_FORCE_OAUTH
fi

# RewardKit's Codex judge uses the CLI's ordinary ChatGPT login cache. Seed it
# from the selected vault material only when no cache exists. If a cache is
# already present, require an exact match: silently preferring a refreshed or
# shared cache could charge the wrong subscription. Shared-cache refresh
# topologies are therefore unsupported and fail closed rather than overwriting
# either credential. A hard-link publication atomically refuses replacement.
#
# Any seeding failure is an intentional void: exit before RewardKit and leave
# no reward.json. Harbor must record a verifier exception, not turn broken
# judge authentication into a model score of zero.
codex_auth_file="${codex_home}/auth.json"
codex_auth="${CODEX_AUTH_JSON:-}"
if [ -z "$codex_auth" ] && [ -n "${CODEX_AUTH_JSON_B64:-}" ]; then
    # Command substitution strips trailing newlines. Append a sentinel inside
    # the substitution, then remove only that sentinel after decode so raw and
    # base64 transports publish byte-identical auth.json files.
    if ! codex_auth="$(
        printf '%s' "$CODEX_AUTH_JSON_B64" | base64 --decode || exit
        printf x
    )"; then
        echo "could not decode Codex subscription credential" >&2
        exit 1
    fi
    codex_auth="${codex_auth%x}"
fi
if [ -n "$codex_auth" ]; then
    if [ -e "$codex_auth_file" ] || [ -L "$codex_auth_file" ]; then
        if [ ! -f "$codex_auth_file" ] || [ -L "$codex_auth_file" ] || \
           ! printf '%s' "$codex_auth" | cmp -s - "$codex_auth_file"; then
            echo "Codex subscription cache does not match selected credential" >&2
            exit 1
        fi
    else
        previous_umask="$(umask)"
        umask 077
        if ! mkdir -p "$codex_home" || ! chmod 700 "$codex_home"; then
            echo "could not prepare Codex subscription cache directory" >&2
            exit 1
        fi
        codex_auth_tmp=""
        cleanup_codex_auth_tmp() {
            if [ -n "$codex_auth_tmp" ]; then
                rm -f -- "$codex_auth_tmp"
            fi
        }
        ignore_codex_auth_cleanup_failure() {
            cleanup_codex_auth_tmp || :
        }
        trap ignore_codex_auth_cleanup_failure EXIT
        trap 'exit 1' HUP INT TERM
        if ! codex_auth_tmp="$(mktemp "${codex_home}/.auth.json.XXXXXX")"; then
            echo "could not create Codex subscription cache staging file" >&2
            exit 1
        fi
        if ! printf '%s' "$codex_auth" > "$codex_auth_tmp"; then
            echo "could not write Codex subscription cache staging file" >&2
            exit 1
        fi
        if ! chmod 600 "$codex_auth_tmp"; then
            echo "could not secure Codex subscription cache staging file" >&2
            exit 1
        fi
        # A successful write is not enough: require the complete private file
        # to reach its filesystem before the atomic no-clobber publication.
        if ! python3 - "$codex_auth_tmp" <<'PY'
import os
import sys

fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    os.fsync(fd)
finally:
    os.close(fd)
PY
        then
            echo "could not durably write Codex subscription cache staging file" >&2
            exit 1
        fi
        if ! ln "$codex_auth_tmp" "$codex_auth_file" 2>/dev/null; then
            # Another process won the no-clobber publication race. It is safe
            # to share only if it published the exact selected credential.
            if [ ! -f "$codex_auth_file" ] || [ -L "$codex_auth_file" ] || \
               ! cmp -s "$codex_auth_tmp" "$codex_auth_file"; then
                echo "Codex subscription cache does not match selected credential" >&2
                exit 1
            fi
        else
            # The link is visible atomically, but the directory entry is not
            # durable until its containing directory is synced as well. If
            # that fails, remove only the link to our staging inode and leave
            # the run void rather than claiming a durable cache exists.
            if ! python3 - "$codex_home" <<'PY'
import os
import sys

flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
fd = os.open(sys.argv[1], flags)
try:
    os.fsync(fd)
finally:
    os.close(fd)
PY
            then
                if [ "$codex_auth_tmp" -ef "$codex_auth_file" ]; then
                    rm -f -- "$codex_auth_file"
                fi
                echo "could not durably publish Codex subscription credential" >&2
                exit 1
            fi
        fi
        if cleanup_codex_auth_tmp; then
            codex_auth_tmp=""
        else
            # Both names are private mode-0600 links to the same inode inside
            # the fixed mode-0700 cache directory. A failed unlink creates no
            # additional reader, so warn and retry from the EXIT trap without
            # voiding an otherwise valid judge run.
            echo "could not remove Codex subscription cache staging file" >&2
        fi
        umask "$previous_umask"
    fi
fi

mkdir -p "$verifier_log_dir"

rewardkit "$rewardkit_tests_dir" \
    --workspace "$rewardkit_workspace" \
    --output "$reward_file"
status=$?

if [ ! -s "$reward_file" ]; then
    echo "rewardkit produced no reward.json (exit ${status})" >&2
    echo '{"reward": 0.0, "mean_score": 0.0, "rubric": 0.0}' > "$reward_file"
    exit 1
fi

cat "$reward_file"
exit $status
