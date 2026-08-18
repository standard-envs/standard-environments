#!/bin/bash
# Grades the APEX rubric with rewardkit. Emits /logs/verifier/reward.json with:
#   rubric      - weighted mean of the binary criteria  (APEX "Mean score")
#   mean_score  - same value, named for the upstream metric
#   reward      - 1.0 only if every criterion passed    (APEX "Pass@1")
set -uo pipefail

verifier_log_dir="${GE_VERIFIER_LOG_DIR:-/logs/verifier}"
rewardkit_tests_dir="${GE_REWARDKIT_TESTS_DIR:-/tests}"
rewardkit_workspace="${GE_REWARDKIT_WORKSPACE:-/app}"
reward_file="${verifier_log_dir}/reward.json"

# These switches are deliberately created inside the verifier container, not
# declared in [verifier.env]. Harbor scrubs every captured artifact using the
# values of sensitive-looking declared env keys; publishing AUTH=1 there would
# corrupt every digit 1 in reward.json. The script-local values never enter
# Harbor's scrub set.
export REWARDKIT_FORCE_OAUTH=1
export CLAUDE_FORCE_OAUTH=1

# RewardKit's Codex judge uses the CLI's ordinary ChatGPT login cache. Seed it
# from the vault material only when no cache exists: Codex refreshes tokens in
# this file during a long run, and overwriting it would restore a stale access
# token. A hard-link publication is atomic and refuses to replace a cache that
# appeared after the initial check.
codex_home="${CODEX_HOME:-${HOME:-/tmp}/.codex}"
codex_auth_file="${codex_home}/auth.json"
if [ ! -f "$codex_auth_file" ]; then
    codex_auth="${CODEX_AUTH_JSON:-}"
    if [ -z "$codex_auth" ] && [ -n "${CODEX_AUTH_JSON_B64:-}" ]; then
        if ! codex_auth="$(printf '%s' "$CODEX_AUTH_JSON_B64" | base64 --decode)"; then
            echo "could not decode Codex subscription credential" >&2
            exit 1
        fi
    fi
    if [ -n "$codex_auth" ]; then
        umask 077
        mkdir -p "$codex_home"
        chmod 700 "$codex_home"
        codex_auth_tmp="$(mktemp "${codex_home}/.auth.json.XXXXXX")"
        printf '%s' "$codex_auth" > "$codex_auth_tmp"
        chmod 600 "$codex_auth_tmp"
        if ! ln "$codex_auth_tmp" "$codex_auth_file" 2>/dev/null; then
            # Another process won the no-clobber publication race. Its cache is
            # authoritative; never replace a file Codex may already refresh.
            test -f "$codex_auth_file" || {
                rm -f "$codex_auth_tmp"
                echo "could not publish Codex subscription credential" >&2
                exit 1
            }
        fi
        rm -f "$codex_auth_tmp"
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
