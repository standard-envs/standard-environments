#!/bin/sh
# Start the runner with the one-job configuration Batch passed in; its exit is the container's.
set -eu
config="${RUNNER_JIT_CONFIG:?RUNNER_JIT_CONFIG is not set}"
# The job's steps inherit the runner's environment, so the configuration leaves it first.
unset RUNNER_JIT_CONFIG
exec /home/runner/actions-runner/run.sh --jitconfig "$config"
