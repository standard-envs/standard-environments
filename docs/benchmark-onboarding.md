---
okf_summary_path: okf/runbooks/benchmark-onboarding.md
---

> **OKF summary:** [`okf/runbooks/benchmark-onboarding.md`](../okf/runbooks/benchmark-onboarding.md)
> This legacy document remains the complete reference until migration is verified.

# Onboarding a benchmark onto the GCP Batch lane

What a dataset needs so its tasks run on `--sandbox gcpbatch` (ticket 121) with the
platform's agents (Codex CLI, Claude CLI) and judges, end to end, and land `batch_attested`.
Reference datasets that pass: `apex-agents`, `agencybench`, `ace-food` (`harbor-datasets/<ds>/`
on beast; each has `environment/PROTOCOL.md`, `build.sh`, `environment/{agent,grader}/Dockerfile`).

## 1. Task shape (checked at submit; each failure is a named refusal)

- `task.toml` `[environment] docker_image = "<ds>-env:<ver>"` -- a prebuilt image, never a
  per-task Dockerfile build on the VM. Tag it; the platform pins it to a registry digest (§3).
- `[verifier] environment_mode = "separate"` and `[verifier.environment] docker_image =
  "<ds>-grader:<ver>"`. The grader phase is a Harbor regrade in its own VM; a shared-mode
  verifier cannot be regraded and is refused (`task verifier resolves to shared mode`).
- No `[[steps]]` (regrade does not support multi-step tasks).
- `artifacts = [...]` names exactly what crosses from the agent world to the grader
  (`/app/answer.md`, `/workdir`, ...). A `[[verifier.collect]]` hook may guarantee it exists.
- `[verifier.env]` lists the credential and selector names the grader may read, as
  `${NAME:-}` interpolations only. The platform injects them from the job's credentials;
  `GOOGLE_*`/`CLOUDSDK_*` can never be referenced.

## 2. Images: two per dataset, built from Dockerfiles

- **Agent image** (`<ds>-env`): the world plus the agent CLIs (`@anthropic-ai/claude-code`,
  `@openai/codex` via npm). No rubric, no judge credentials, no gold data.
- **Grader image** (`<ds>-grader`): `harbor-rewardkit[all]` plus the judge CLIs. Per-task
  `tests/` are layered on with `FROM <ds>-grader:<ver>` + `COPY . /tests/` because Harbor does
  not upload `tests/` into a separate verifier at runtime.
- `tests/test.sh` seeds judge auth itself (`CODEX_AUTH_JSON` -> `$CODEX_HOME/auth.json`, a
  permissive codex `config.toml`) and exports `REWARDKIT_FORCE_OAUTH=1` there, not in
  `[verifier.env]` (Harbor's scrubber redacts `*AUTH*`/`*KEY*`/`*TOKEN*` values everywhere).
- Judges: `REWARDKIT_JUDGE=codex|claude-code` only. `agy` has no in-container auth path and
  cannot grade on this lane (ruling 2026-08-28).
- Build and validate on beast (amd64). Batch VMs are amd64; a Mac builds arm64 by default.

## 3. Push, record, bake, apply

The platform does the push and record itself (ticket 312): submitting a task whose images
have no registry row starts `dataset-images/plain/<org>` on the orchestrator, which builds on the
build host over ssh if needed (`build.sh --agent|--grader`), pushes, and records. By hand:
`ge-ingest dataset-images plan <org>` (dry run) / `publish <org>` / `publish --all`.
Needs `GE_API_IMAGE_BUILD_HOST=beast`, `GE_API_DATASET_CATALOG_ROOT=<beast catalog>`, a
Temporal dev server (`brew install temporal`; `mise run temporal`) and `mise run orchestrator`.
The manual equivalent, still valid:

```
# on beast, after ./build.sh                                      (amd64 only)
gcloud auth print-access-token | docker login -u oauth2accesstoken --password-stdin https://us-east1-docker.pkg.dev
docker tag <ds>-env:<ver> $R/<ds>-env:<ver> && docker push $R/<ds>-env:<ver>      # same for -grader
# on the worker host: one environment_images row per image (what the VM pulls)
uv run python scripts/push_task_image.py record <ds>-env:<ver> $R/<ds>-env@sha256:<digest>
uv run python scripts/push_task_image.py record <ds>-grader:<ver> $R/<ds>-grader@sha256:<digest>
# bake the dataset's boot image so the VM never pulls layers cold
make bake-batch-boot-image GE_BATCH_PROJECT=<project> GE_BATCH_ZONE=us-east1-b \
  GE_BATCH_RUNNER_SA=ge-batch-runner@<project>.iam.gserviceaccount.com \
  IMAGES="$R/batch-runner@sha256:… $R/<ds>-env@sha256:… $R/<ds>-grader@sha256:…"   # --family ge-batch-<ds>; runner digest from the build's `pushed …` line
```

Then add the dataset to `infra/gcpbatch/<env>.auto.tfvars`:

```
datasets = { "<ds>" = { boot_image_family = "ge-batch-<ds>" } }   # machine_type / boot_disk_gb optional
```

`make tf-apply`, and put `terraform output -json dataset_boot_images` into
`GE_GCPBATCH__DATASET_BOOT_IMAGES` on the worker. The dataset key is the task org
(`tasks.org`); an unlisted dataset boots the stock image and pulls cold. Rebake after
every image push. Machine type, spot, and the placement fallback are runtime settings
(`infra/gcpbatch/README.md`), not per-dataset infrastructure.

## 4. Run and verify

```
ge-ingest job-submit <task_id> --agent codex --model openai/<model> --credential-id <codex cred> \
  --judge-credential-id <codex cred> --env REWARDKIT_JUDGE=codex \
  --sandbox gcpbatch --project <project> --region us-east1
```

Done when the trial row reads `_ge_evidence_authority = "batch_attested"` with a scored
reward. Anything else names its reason (`batch_grader_incomplete`, `batch_task_digest_mismatch`,
...). Grader stdout is under `<GE_DATA_DIR>/runs/gcpbatch/<job>/grader/jobs/<job>/<trial>/verifier/`.
The VM's own log is in Cloud Logging, `batch_task_logs`, filtered by the job uid.

## How a run actually assembles itself on the VM

Nothing task-specific is baked into an image. Per trial, on a fresh private VM:

1. **Runner container** (`batch-runner@sha256`, resident on the boot disk) reads the phase
   manifest from the staging bucket and materialises the task bundle by digest from the CAS
   into `/work`: `task.toml`, `instruction.md`, `environment/`, `tests/`, `solution/`.
2. **Images** are `docker pull`ed by digest from Artifact Registry and re-tagged to the local
   names the bundle uses (`<ds>-env:<ver>`, `<ds>-grader:<ver>`). With the dataset's baked
   boot image the layers are already present and this is a manifest check (~1 s).
3. **Agent phase**: Harbor brings the agent container up from `<ds>-env` (docker compose,
   `[environment]` cpus/memory/network), runs any `environment/entrypoint.sh` the task
   declares, writes the instruction in, then the *agent adapter* takes over. Adapters live in
   Harbor (`harbor/agents/installed/*.py`: codex, claude_code, trae_agent, grok_build,
   gemini_cli, ...). Each one checks whether its CLI is already in the container and installs
   it if not (codex: apt `curl bash nodejs npm ripgrep` + `npm install -g @openai/codex`), then
   execs the CLI inside the container with the credential env the platform injected from the
   job's *agent* credential channel (`CODEX_AUTH_JSON`, `CLAUDE_CODE_OAUTH_TOKEN`,
   `OPENROUTER_API_KEY`, ...). Baking the CLIs into `<ds>-env` only saves the install time.
   When the agent exits, Harbor copies `artifacts` out of the world, tears the container down,
   and the runner uploads the trial tree (`agent/`, `artifacts/`, logs) to the bucket.
4. **Grader phase** (second VM): the runner materialises the task and the agent tree, then
   `harbor jobs regrade` builds the per-task verifier image on the spot (`tests/Dockerfile`:
   `FROM <ds>-grader:<ver>` + `COPY . /tests/`, seconds because the base is resident), starts
   it with the collected artifacts mounted, injects only `[verifier.env]` names from the
   *judge* credential channel, and runs `tests/test.sh`, which seeds judge auth and calls
   Reward Kit. `reward.json` + `reward-details.json` come back; the tree is uploaded.
5. The worker materialises the grader tree, runs the batch evidence conjunction, and ingests
   the trial through the same path as a local run.

## What each harness (agent adapter) needs

| adapter (`--agent`) | needs in the agent image | credential channel env | notes |
|---|---|---|---|
| `codex` | nodejs/npm (installs `@openai/codex` if absent) | `CODEX_AUTH_JSON` (oauth) or `OPENAI_API_KEY` | model via `--model openai/<name>` |
| `claude-code` | nodejs/npm (installs `@anthropic-ai/claude-code` if absent) | `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` | |
| `trae-agent`, `grok-build`, `gemini-cli`, ... | python/node per adapter | the provider key the adapter names | not validated on this lane this session |
| `nop` / `oracle` | nothing | none | `oracle` copies `solution/` into the world; used for smoke |

Judges are separate: `REWARDKIT_JUDGE=codex|claude-code` with the *judge* credential;
they run in the grader image, never the agent image.

## Known gaps

- Multi-container tasks (`apex-swe`: main + services + collector) are untested on this lane.
- Tasks whose agent image is built per task (a `Dockerfile` under `environment/`) are refused
  until built, pushed, and recorded like any other image.
