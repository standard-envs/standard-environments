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
  IMAGES="$GE_GCPBATCH__RUNNER_IMAGE $R/<ds>-env@sha256:… $R/<ds>-grader@sha256:…"   # --family ge-batch-<ds>
```

Then add the dataset to `infra/gcpbatch/<env>.auto.tfvars`:

```
datasets = { "<ds>" = { boot_image_family = "ge-batch-<ds>" } }   # machine_type / boot_disk_gb optional
```

`make tf-apply`, and put `terraform output -json dataset_instance_templates` into
`GE_GCPBATCH__DATASET_INSTANCE_TEMPLATES` on the worker. The dataset key is the task org
(`tasks.org`); an unlisted dataset runs on the stock template and pulls cold. Rebake after
every image push.

## 4. Run and verify

```
ge job-submit <task_id> --agent codex --model openai/<model> --credential-id <codex cred> \
  --judge-credential-id <codex cred> --env REWARDKIT_JUDGE=codex \
  --sandbox gcpbatch --project <project> --region us-east1
```

Done when the trial row reads `_ge_evidence_authority = "batch_attested"` with a scored
reward. Anything else names its reason (`batch_grader_incomplete`, `batch_task_digest_mismatch`,
...). Grader stdout is under `<GE_DATA_DIR>/runs/gcpbatch/<job>/grader/jobs/<job>/<trial>/verifier/`.
The VM's own log is in Cloud Logging, `batch_task_logs`, filtered by the job uid.

## Known gaps

- Multi-container tasks (`apex-swe`: main + services + collector) are untested on this lane.
- Tasks whose agent image is built per task (a `Dockerfile` under `environment/`) are refused
  until built, pushed, and recorded like any other image.
