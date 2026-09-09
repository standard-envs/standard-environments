# Benchmark-native harness validation tools

The maintained inventory and status live in [OKF](../../okf/agents/README.md).
These tools prepare **local Harbor trials**. An explicit option also builds the
task's local verifier image. They do not publish datasets, change API admission,
mint credentials, or overwrite historical results.

## Reproduce the sampled APEX prose contract

`prepare_apex_trial.py` supports the sampled six-server APEX-Accounting
`message_in_console` task shape. It is not a general APEX converter. It rejects
file-output tasks, different MCP declarations, symlinks, source checksum drift,
mutable image tags, existing output directories and unmatched patch contents.
It needs the normal GE Python environment and GNU `patch`.

Supply a source checksum from the retained evidence or an independently checked
source revision. Do not compute a new expected checksum merely to bypass drift.
The source may be the original converted task or the earlier transport-only
diagnostic copy; its identity must match the checksum you supply.

```bash
python scripts/agents/prepare_apex_trial.py \
  --source /path/to/apex-accounting-task \
  --source-checksum 1c60ff3da384ba891526e51466fb30e8a102fecc562cf8e80458ba7fc86ec67a \
  --output /path/to/new-local-bundle \
  --native-image sha256:47b711970afb21cb565e2bf5c38f2813fe50a8d60946ee7a69507b8fbbf32f08 \
  --grader-image sha256:1d75802f39f2e985352d557054af56df625989d2dc24def61a03cbbff49c08fd \
  --build-local-verifier
```

Those image IDs identify the retained local images, not remotely downloadable
registry references. On another worker, build or obtain the same benchmark
environment and grader toolchain, then supply their inspected immutable image
references. The native image must contain the pinned Archipelago runtime and
the loopback proxy below. A digest-shaped string alone is not runtime proof.

The output contains:

- `task/`: an independent copy with digest-pinned images, the console-delivery
  instruction and the required-prose guard. Rubrics and initial state are unchanged.
- `agent.json`: an explicit Archipelago Truncated Tools configuration, including
  recovery and answer-delivery policies, with no model or credentials selected.
- `preparation.json`: source/prepared task checksums, patch hashes, agent-config
  hash and supplied image identities. This is preparation evidence, not a score.

With a registry manifest reference (`registry/repository@sha256:…`) for the grader
base, omit `--build-local-verifier` and Harbor builds the separate verifier from
the patched `tests/` directory normally. A bare local image ID is **not** a valid
BuildKit `FROM`: it is interpreted as a Docker Hub repository/tag. The tool rejects
that combination before creating output.

For local grader IDs, `--build-local-verifier` explicitly bakes the patched tests
with Docker's legacy builder, then pins the resulting verifier image ID in the
task and receipt. This path is verified with Docker 29.7.2; it requires the legacy
builder and fails if it is unavailable. Its build is limited to 4 GiB, two CPUs
and 600 seconds. No mutable-tag fallback is used. Image/cache layers may remain
after a build failure, but no partial task bundle is published.

Do not substitute an unrelated prebuilt verifier: it would skip the new guard
or use the wrong rubric. Task runtime resource settings remain those of the
source task. Non-building preparation is content-deterministic; local builds
record their actual output ID and need not reproduce an older image's bytes.

### Rebuild the native environment layer

The recipe retains the original benchmark MCP applications in the supplied
base image. The installer fetches an immutable Archipelago revision and its
frozen lock; the new layer adds only its runtime and a FastMCP HTTP proxy over
the six declarations in `recipes/apex-mcp.json`. The preparation validator uses
that same declaration file. No world data or credentials belong in this image.

Send only these build inputs, not the whole checkout:

```bash
set -o pipefail
tar -cf - \
  packages/ge-core/src/ge_core/benchmark_agents/install_archipelago.sh \
  scripts/agents/recipes/Dockerfile.apex \
  scripts/agents/recipes/apex_bridge.py \
  scripts/agents/recipes/apex-mcp.json \
  scripts/agents/recipes/apex_bridge_start.sh | \
  docker build --build-arg BASE_IMAGE=YOUR_DIGEST_PINNED_APEX_ENVIRONMENT \
    -f scripts/agents/recipes/Dockerfile.apex -t local-native-apex -
docker image inspect --format '{{.Id}}' local-native-apex
```

Pin the resulting ID in a **new** prepared bundle and retain the build evidence.
This reproduces the recipe, not necessarily the historical image's byte identity.
The HTTP proxy listens only on container loopback; do not publish port 8010.
Harbor owns container teardown, including proxy subprocesses. Its healthcheck
first completes `apex-stage`; the native agent then performs MCP initialization.
Verify nonempty tool discovery before a model run.

### Launch and inspect

Use Harbor's `TrialConfig` / `Trial` interface or the GE trusted local runner.
Load `agent.json` as the agent configuration; supply a launch-selected model,
scoped agent credentials, and an outer timeout. Keep the agent's 900-second
runtime limit below Harbor's timeout so it can collect failure artifacts.

For OpenRouter, select the model through the existing free-model catalog
(`GET /agents/openrouter/models?free_only=true`) and use a short-lived,
model-restricted gateway key. Supply `LITELLM_PROXY_API_BASE` and
`LITELLM_PROXY_API_KEY` in the agent environment, never a master key. Free runs
should also set provider `max_price` to zero in `orchestrator_extra_args.extra_body`.
The prepared configuration itself does not impose a provider spend ceiling.

Clear the task-declared verifier credential environment before selecting a
separate judge route. Set `REWARDKIT_JUDGE`, `REWARDKIT_MODEL` and the judge's
own scoped credentials explicitly; do not pass the agent key to the verifier.
The sampled free Ling route rejects structured outputs and is **not** a
qualified RewardKit judge. The retained DeepSeek judge result is a sampled
protocol/integration check, not general judge qualification.

Use a fresh trial name and directory, one trial at a time. Revoke both keys in
`finally` cleanup. Never retry into a historical directory. Inspect the actual
answer in `artifacts/tmp/apex_final.tar.gz`, compare its bytes and SHA-256 to
`agent/native.json#answer_delivery`, validate ATIF, and read the separate grader's
reasoning before accepting a result. A native-completed status or raw score
alone does not prove a successful integration.

### Offline regression checks

```bash
PYTHONPATH=. python -m pytest -c pyproject.toml \
  scripts/agents/test_prepare_apex_trial.py -q
python docs/spike/benchmark-native-free-20260908/probe_prose_guard.py \
  --task /path/to/new-local-bundle/task \
  --archive /path/to/retained/empty-answer/apex_final.tar.gz
```

The four verifier probes use disposable, network-disabled containers capped at
2 GiB and one CPU. They distinguish absent/blank prose (zero, no judge), valid
prose (continues to explicit judge selection), and invalid UTF-8 (grading error,
no reward). The historical empty answer with an incidental workbook change must
also score zero without judging. They do not establish oracle or model capability.
