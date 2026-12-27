# infra/gcpbatch — the GCP Batch execution lane (ticket 121)

Declares everything the `gcpbatch` runner consumes **by name**: a private VPC
with NAT-only egress, the runner and worker service accounts, the `ge` and
`ge-team-operator` Artifact Registry repos, the batch bucket (the record of every finished run, so
it has no delete rule, ticket 453), and the boot image families
Batch jobs boot from. Image families live in `*.auto.tfvars`;
machine type, spot, and disk size are runtime settings (below).

```
cd infra/gcpbatch/bootstrap && terraform init && terraform apply -var project_id=<project>
cd .. && terraform init -backend-config=bucket=<project>-tfstate && terraform apply -var project_id=<project>  # overrides poc.auto.tfvars; needs TF_VAR_batch_worker_token_creators and TF_VAR_operator_impersonator_member (.env.local.example)
terraform output            # names -> GE_GCPBATCH__* (see below)
```

Before a fresh project's first root apply (`bootstrap` creates only `<project>-tfstate`), ensure:
- `<project>-cas` exists (`main.tf` reads it as a data source) and `<project>-gateway-calls` exists (created by `infra/litellm/gcp`).
- The dataset and kernel boot image families in `poc.auto.tfvars` exist in the project, or override `datasets` and `kernel_boot_images` (for example `-var datasets='{}' -var kernel_boot_images='{}'` or a project-specific tfvars file).
- The runner signer hosts in `poc.auto.tfvars` belong to the poc project, so override them (`-var runner_build_event_instances='{}'`) until the new project has its own signer host.

That is a new project's first bring-up. After it, every release's Deploy applies this root
(`infra/terraform-roots.toml`, okf/runbooks/main-vm.md "After a merge that changes the VM's
config"), so a change here goes live with the release that carries it, not by a hand `terraform apply`.

Runtime settings, all names:

| Setting | Output |
|---|---|
| `GE_GCPBATCH__PROJECT` / `REGION` | `project_id` / `region` |
| `GE_GCPBATCH__BUCKET` | `bucket` |
| `GE_GCPBATCH__BOOT_IMAGE` / `DATASET_BOOT_IMAGES` | `boot_image` / `dataset_boot_images` (JSON) |
| `GE_GCPBATCH__RUNNER_SERVICE_ACCOUNT` | `runner_service_account` |
| `GE_GCPBATCH__CANARY_RUNNER_SERVICE_ACCOUNTS` | `canary_runner_service_accounts` (JSON map, defaults empty) |
| `GE_GCPBATCH__NETWORK` / `SUBNETWORK` | `network` / `subnetwork` |
| `GE_GCPBATCH__REGISTRY_HOST` | `<region>-docker.pkg.dev` |
| `GE_GCPBATCH__RUNNER_IMAGE` | `<registry>/ge/batch-runner:main` (tag) or `<registry>/ge/batch-runner@sha256:<digest>` (explicit digest); tags resolve afresh (`RegistryImageResolver` keeps no cache, 2026-11-21), and successful resolution selects a digest. A direct adapter launch without a prepared digest may pass its configured tag to Batch on an ordinary lookup error such as registry access denial; reported missing images and failed fresh inspections use their refusal or preparation paths. Worker-bound launches use their stored digest. |
| `GE_GCPBATCH__WORKER_SERVICE_ACCOUNT` | `worker_service_account` |

The runner sets `allocationPolicy.serviceAccount` to the job's saved account
or the shared runner account for ordinary jobs. The worker
holds no key: it impersonates `worker_service_account` from its own identity
(the main VM's runtime account, granted in `infra/control-plane/dev`, or a
laptop's `gcloud auth application-default login`, granted by
`batch_worker_token_creators`), and every token it mints lasts at most an hour.

### Job identity canary (STA-325)

For an authorized canary, set `retain_canary_job_objects_role = true`, reserve
fresh GE job UUIDs in `job_identity_canaries`, and provision them through the
release's Terraform job. The principal chose a probe job that runs as the
canary account over a GE submission (2026-12-15, ADR-0036 rollout step 2), so
the worker setting above stays empty. A GE submission would instead need the
`canary_runner_service_accounts` output JSON in that setting and the reserved
`JobSpec.job_id`; the ordinary API allocates its own UUID.

Use disposable objects to check that each VM can read its manifest, append and
resume live output, overwrite its completion marker, and is denied writes to
a sibling prefix. Check the actual VM identity, job secret, CAS handoff and
quota before wider rollout. Finish the canaries before removing their
Terraform entries or downgrading the worker. Keep `retain_canary_job_objects_role`
enabled between canaries so the next one reuses the role ID. The flag defaults
to `false`. Removing the managed folders preserves the stored objects. The
shared account retains its bucket write grant during this rollout. See
[ADR-0036](../../okf/adrs/adr-0036-gcp-batch-job-write-isolation.md).

**The Batch image carries the toolchain; worker code ships by digest.** The
image includes Harbor, its runtime dependencies and the bootstrap. ge-core and
its workspace wheels come from the launching worker: the deployed control-plane
image sets `GE_RUNNER__CODE_WHEELS_DIR` to prebuilt wheels under
`/opt/ge/runner-code`; without that setting, a local checkout falls back to
building them once per process. For each new phase, the worker puts missing wheel
digests in shared CAS and names the selected wheel filenames and digests in the
Batch job. The VM bootstrap verifies and installs those exact bytes. A
worker-bound phase keeps its selected image and wheel inputs; launch uses the
stored runner-image digest without a new registry probe. A direct adapter
launch without a prepared digest follows the tag-resolution behavior in the
setting row above.

The image contract covers the Harbor pin, exported requirements, bootstrap
bytes and image recipe. Missing or incompatible toolchain images are prepared
automatically before a new phase launches. Changes confined to ge-core/workspace
runtime wheels need no image rebuild if the Harbor pin, toolchain requirements,
bootstrap bytes and image recipe stay unchanged.
See [runner code ships per
job](../../okf/runbooks/worker-loop.md#runner-code-ships-per-job-2026-09-23) and
[automatic runner image preparation](../../okf/runbooks/worker-loop.md#automatic-runner-image-preparation-2026-10-01).

Manual toolchain-image publication on beast remains an operator option.
`GE_BATCH_REGISTRY` defaults from `.env`'s `GE_GCPBATCH__RUNNER_IMAGE`, or name
it explicitly:

    DOCKER_HOST=ssh://beast make build-batch-runner
    # or, without a populated .env:
    GE_BATCH_REGISTRY=us-east1-docker.pkg.dev/<project>/ge DOCKER_HOST=ssh://beast make build-batch-runner

The next runner preparation reads the `:main` tag. After a standalone push,
restart the control worker to record the new lane readiness verdict. Launch and
preparation still verify the chosen image.

See also `okf/runbooks/benchmark-onboarding.md` for the per-dataset checklist.

#### Identity probe (STA-325)

`python -m ge_core.gcp_batch.identity_probe` checks the managed-folder boundary (ADR-0036)
from the canary account's side. It exits 0 only when every check passes; `--format json`
prints the report instead of one line per check.

    python -m ge_core.gcp_batch.identity_probe --project <project> --bucket <batch-bucket> \
      --job-id <canary-uuid> --other-job-id <sibling-uuid> --format json

The probe reads Application Default Credentials, so it must run as the canary account: inside
a GCP Batch task whose VM runs as that job's service account (`canary_runner_service_accounts`).
A run from a laptop tests the operator's identity instead. This repo has no runbook for starting
the probe inside such a task, and no Terraform grants an operator impersonation of a canary account.

- `--seed-manifest`: needed only when no `manifest.json` exists for the phase, which is the case
  for a probe job that GE did not submit (ADR-0036 step 2). It writes a synthetic one; if one
  already exists, that check fails rather than overwriting it. A GE-submitted canary already has
  its manifest, because submission writes it before the VM is placed, so omit the flag there.
- `--own-secret` and `--other-secret` each need a Secret Manager secret with an enabled version.
  A full resource path (`projects/<project>/...`) must name the same project as `--project`: the
  probe refuses another project before it calls GCP.
  A submitted job creates its own secret, `ge-job-<job_id>`, with the job's account as accessor.
  A hand-made secret needs `roles/secretmanager.secretAccessor` granted to the canary account, on
  the own secret only. Create the other secret first: the deny check passes on any 403, so an
  absent secret could look refused.
- `--cas-bucket` (must differ from `--bucket`) with `--cas-read-digest sha256:<64 lowercase hex>`:
  the digest must already exist in the CAS bucket. `--cas-bucket` alone also adds a deny check.
  The probe attempts one write to `probe-deny/<job>/outside-sha256-<nonce>.json`, which must be refused. If it is
  ever allowed, the probe tries to delete that object, which the canary account cannot do on CAS,
  so the object stays and the check fails.
- `--cas-write-probe` (needs `--cas-bucket`) writes one synthetic JSON object under CAS `sha256/`.
  The probe never deletes it, and the canary account has no delete role on CAS, so omit the flag
  if you do not want that object.

A run writes objects and deletes none of them on success: two live batches under
`jobs/<canary>/<phase>/live/<trial>-<nonce>/batches/`, a marker `done.json.sta-325-<nonce>.json`
beside `done.json`, and the seeded manifest if used. Each run uses a fresh trial name and nonce,
so it never overwrites a real `done.json` or live batch.

### Private team asset reads (STA-1072)

`team_private_asset_buckets` (default `[]`) allowlists restricted private buckets in
this project for `team_private_asset_grants`, an opt-in per-job map (default `{}`);
unset, neither adds a role or IAM binding. Each entry names an asset id, an assigned
`job_id` from `job_identity_canaries`, an allowlisted `bucket`, and an `object_prefix`.
A trailing `/` makes a prefix grant; otherwise the grant matches one exact object and
requires a positive `generation` and a `sha256:<64 lowercase hex>` checksum. A
`geTeamPrivateAssetReader` custom role permits only `storage.objects.get`, bound per
job with an object or prefix condition and never at project level. Grants are
operator-applied per job, and prefix grants do not list objects. See
[ADR-0036](../../okf/adrs/adr-0036-gcp-batch-job-write-isolation.md) for the full
contract, validation bounds, metadata caveat and `retain_team_private_asset_reader_role`.

## Boot image with pre-pulled platform images

Before baking, apply this Terraform root to provision the Cloud Logging sink and
`ge-batch-bake-events` topic in the Batch project. The operator's active gcloud
account needs `pubsub.topics.attachSubscription` on the topic,
`pubsub.subscriptions.create` in the project and `pubsub.subscriptions.consume`
and `pubsub.subscriptions.delete` on the temporary `ge-bake-` subscriptions.
The sink's writer publishes the shutdown events.

Every Batch phase boots a fresh VM, so a stock image re-pulls every task image
from Artifact Registry (apex env is 5.57 GB: ~5.5 min per phase). Bake once:

    make bake-batch-boot-image GE_BATCH_PROJECT=<project> GE_BATCH_ZONE=us-east1-b \
      GE_BATCH_RUNNER_SA=ge-batch-runner@<project>.iam.gserviceaccount.com \
      IMAGES="--family ge-batch-<dataset> <runner@sha256:…> <env@sha256:…> <grader@sha256:…>"

**One boot image family per dataset** (principal, 2026-08-28): platform images differ
per dataset and a single family would grow without bound, so bake `--family
ge-batch-<dataset>` (e.g. `ge-batch-apex-agents`) holding the runner plus that
dataset's env/grader images, and list it under `datasets` in the tfvars.
Deploy's apply of this root resolves the family: the next merge's, or, after a bake
with no merge, the one a dispatched `gh workflow run migrate-database.yml` starts.
`terraform output -json dataset_boot_images`
feeds `GE_GCPBATCH__DATASET_BOOT_IMAGES`. The runner still pulls by digest; with the layers
resident that is a manifest check. Run an explicit bake with updated digest refs after every
`scripts/push_task_image.py`. Because baked disks freeze `cloud-batch-agent` (observed
2026-12-03 in STA-81, ~97 days after baking, when 2026-08-28 images carrying
`cloud-batch-agent_20260708.00_p00` were rejected with `FailedPrecondition: outdated Batch
agent version used`), each baked image stores its resolved source image, flags, and
digest-pinned refs in its GCE `--description` JSON. Pass
`IMAGES="--family ge-batch-<dataset> --rebake"` to refresh only the base image and Batch
agent using those recorded digests (fails closed without a valid recorded recipe; families
baked before STA-348 need one explicit bake first).

### Sysbox boot image

A task whose compose sets `runtime: sysbox-runc` (Docker inside a task without
`privileged`, `okf/schemas/task-toml.md`) needs a host with the Sysbox runtime, and a
stock Batch VM has none. Add `--sysbox` ahead of the refs in `IMAGES`
(`IMAGES="--family ge-batch-<dataset> --sysbox <runner@sha256:…> …"`, like `--family`) to
install `fuse3` and Sysbox CE 0.7.1, pinned by sha256, before the images pull; then list
that family under the dataset's org in `datasets`, as above. Without Sysbox on the host
the environment fails to start.

## Machine type, spot, and placement fallback (inline instance policy)

Batch jobs no longer use instance templates (a template silently pins the machine type).
The runtime builds an inline instance policy per job from:

- `GE_GCPBATCH__BOOT_IMAGE` / `GE_GCPBATCH__DATASET_BOOT_IMAGES` — family self-links from
  `terraform output boot_image` / `dataset_boot_images`.
- `GE_GCPBATCH__MACHINE_TYPE` (default `e2-standard-4`), overridable per job via
  `sandbox.machine_type`.
- `GE_GCPBATCH__PROVISIONING_MODEL=STANDARD|SPOT`, overridable per job via
  `sandbox.provisioning_model`. The code default is `STANDARD`; the hosted deployment sets
  `SPOT` (`infra/main-vm/env.example`, 2026-11-10). Spot draws on the `PREEMPTIBLE_CPUS`
  regional quota (0 on a fresh project — request it first; 5,000 per batch region here); a
  preempted phase is re-run from scratch, up to twice.
- `GE_GCPBATCH__EXTERNAL_IP=true|false` (code default `false`; the hosted deployment sets
  `true`, 2026-11-10): each VM takes a temporary public address, so its traffic skips Cloud
  NAT. NAT bills $0.045 for every GiB in either direction, and a Codex trial pulls 0.75 to
  1.5 GiB of model responses (measured on 22 VMs, 2026-11-10); an address costs under a cent
  an hour. Ingress stays denied by `ge-batch-deny-ingress`. Each VM draws one address from
  the region's `IN_USE_ADDRESSES` quota (575 a region here), which placement reads like the
  CPU, instance and disk rows. Unset, VMs have no public address and leave through NAT.
- `GE_GCPBATCH__FALLBACK_MACHINE_TYPE` with `GE_GCPBATCH__PLACEMENT_TIMEOUT_SECONDS`
  (default 600): a SCHEDULED phase whose Batch events report
  `RESOURCE_POOL_EXHAUSTED`, or that outlives the timeout, is cancelled and recreated once
  as `ge-<job>-<phase>-r1` on the fallback type. The POC runs `n2-standard-4` by default
  (200 N2 CPUs of quota, rarely exhausted) with `e2-standard-4` as the fallback.

Shielded-VM options lived on the template; the inline policy does not carry them (Batch
`InstancePolicy` has no shielded config). Recorded as debt on ticket 121.

## Reserve-then-run (placement without the blind wait)

`GE_GCPBATCH__RESERVE_FIRST=true` with `GE_GCPBATCH__ZONES='["us-east1-b","us-east1-c","us-east1-d"]'`:
before each phase the worker creates a one-VM on-demand reservation
(`ge-<job>-<phase>[-rN]-res`) trying `[machine_type, fallback_machine_type]` x zones; each
attempt answers in ~15 s with READY or `ZONE_RESOURCE_POOL_EXHAUSTED`. The Batch job is
then pinned to that zone and consumes the reservation; it is released when the phase ends
(or by the reconciler for terminal jobs). No capacity anywhere -> the job queues unpinned as
before. Requires the `geBatchReserver` custom role on the worker SA (Terraform). The same role
lets the worker list Compute operations, to read when Google began billing a job's machine.
Measured facts behind this: ticket 121 finding (m).

## Placement candidates and lifecycle budgets (ticket 164)

Placement reads an ordered list of typed candidates instead of one region and a zone
list. Order is declared; eligibility is computed per attempt from the machine type being
offered in the zone and the region's quota headroom (`<family>_CPUS`/`CPUS` and
`INSTANCES`, and `SSD_TOTAL_GB` for the pd-balanced boot disks) covering the VMs being
placed. Headroom filters, it never ranks.

- `GE_GCPBATCH__PLACEMENTS` — JSON list, tried in order:
  `[{"region":"us-east1","zones":["us-east1-b","us-east1-c"],"subnetwork":"ge-batch-subnet","machine_types":["e2-standard-4","n2-standard-4"]}, ...]`.
  Every zone must start with `<region>-` and a subnetwork path must not name another
  region; a violation is refused at startup naming both. Every worker sharing a
  database must run the same list: a stored decision is realigned by region at launch
  and advanced by index, so reorder it by draining the lane, not by rolling restarts. When `SUBNETWORK` is set, a
  candidate outside `REGION` must name its own subnetwork (the home subnet exists in
  the home region only) or startup refuses it. **Default when unset: one
  candidate from `REGION` + `ZONES`** (zones default per region when `ZONES` is empty) —
  the home region only, since a fresh estate has Terraform subnets for `REGION` alone.
  Multi-region placement is opt-in: set `GE_GCPBATCH__PLACEMENTS` to a candidate per
  region, built from the Terraform `subnetworks` output (see Regions below).
  `ge_core.gcp_batch.placement.DEFAULT_US_PLACEMENTS` documents the shape for the nine
  US regions (us-east1, us-east4, us-central1, us-south1, us-east5, us-west1, us-west2,
  us-west3, us-west4) — it is that JSON's reference shape, never applied automatically.
- `GE_GCPBATCH__PLACEMENT_TOTAL_SECONDS` (default 1800) — hard per-phase ceiling across
  every candidate; never reset on advancement. `PLACEMENT_TIMEOUT_SECONDS` stays the
  per-attempt advance limit.
- `GE_GCPBATCH__CAPACITY_RETRY_DELAY_SECONDS` (default 900) — reserved: parsed and
  validated now, consumed by the automatic capacity-retry (plan unit U15) in a later PR.
- `GE_GCPBATCH__CANCEL_STUCK_SECONDS` (default 3600) — reserved: parsed and validated now,
  consumed by the janitor (plan unit U14) in a later PR.

An unmapped machine family is a configuration error, never an empty candidate set. A
region whose quota read lacks a row is skipped for that pass with a warning. The worker SA
needs `compute.regions.get`, `compute.machineTypes.get`, `compute.acceleratorTypes.get`
(GPU shapes) and `compute.projects.get` (the `CPUS_ALL_REGIONS` cap) for
the eligibility reads; a 403 on any of them fails placement with the permission named.

## Regions

Every placement candidate region needs its own private subnet, Cloud Router, and Cloud NAT
on `ge-batch-vpc` (plan 164, R26). They are declared once, from `var.regions`. The default
is the home region only, matching the runtime default; opting into multi-region placement
means setting both this map and `GE_GCPBATCH__PLACEMENTS` (from the `subnetworks` output):

```hcl
regions = {
  us-east1    = { subnet_cidr = "10.121.0.0/20" }
  us-east4    = { subnet_cidr = "10.121.16.0/20" }
  us-central1 = { subnet_cidr = "10.121.32.0/20" }
  us-south1   = { subnet_cidr = "10.121.48.0/20" }
  us-east5    = { subnet_cidr = "10.121.64.0/20" }
  us-west1    = { subnet_cidr = "10.121.80.0/20" }
  us-west2    = { subnet_cidr = "10.121.96.0/20" }
  us-west3    = { subnet_cidr = "10.121.112.0/20" }
  us-west4    = { subnet_cidr = "10.121.128.0/20" }
}
```

`for_each` over that map produces `ge-batch-subnet-<region>`, `ge-batch-router-<region>`,
and `ge-batch-nat-<region>`. us-east1 predates the map, so its resources keep their original
names (`ge-batch-subnet`, `ge-batch-router`, `ge-batch-nat`) and `moved` blocks carry the
old single-resource state into the `"us-east1"` instances: `terraform plan` shows only
moves and additions, never a destroy. The `moved` blocks name us-east1 because that is the
committed estate's former home; an installation whose pre-map home was another region
migrates its three resources by hand with `terraform state mv` before applying. `var.region` (registry, staging bucket, provider
default) must stay a key of `regions`; CIDRs must be distinct and non-overlapping.

Outputs: `subnetwork` is the home-region (`var.region`) name for `GE_GCPBATCH__SUBNETWORK`;
`subnetworks` is the region -> subnetwork map. Build `GE_GCPBATCH__PLACEMENTS` from it so
each candidate names its `<region>` and the matching subnetwork (`ge-batch-subnet` for
us-east1, `ge-batch-subnet-<region>` elsewhere):

    terraform output -json subnetworks
    # {"us-east1":"ge-batch-subnet","us-east4":"ge-batch-subnet-us-east4", ...}

Adding a region is one map entry, which the next release's Deploy applies; the runtime picks it up when its
candidate is added to `GE_GCPBATCH__PLACEMENTS`.

The poc estate declares all nine US regions in `poc.auto.tfvars` (applied 2026-09-03:
24 resources, nothing destroyed) and its `.env` lists every zone of every region with
`["n2-standard-4","c2d-standard-4"]` as the machine types. Cloud NAT bills per VM-hour
behind the gateway, so an idle region costs nothing; subnets and routers are free.

## Platform gateway: the route every VM dials (ticket 166)

Agents and judges inside a Batch VM spend against the platform LiteLLM gateway
through a per-job virtual key. The gateway is its own Terraform root,
`infra/litellm/gcp` (ADR-0007), because it must be reachable from every lane,
and a laptop gateway at `host.docker.internal:4000` is reachable from none of
the VMs. Fourteen trials on 2026-09-03 made zero model calls that way and were
scored 0 as "complete" before this section existed.

Addresses and names in the POC estate:

| What | Value |
|---|---|
| Management origin | `terraform -chdir=infra/litellm/gcp output -raw gateway_url` (Cloud Run IAM plus the LiteLLM master key) |
| Runtime origin | `terraform -chdir=infra/litellm/gcp output -raw runtime_gateway_url` (public inference-only facade plus per-job virtual keys) |
| Cloud Run services | `ge-litellm-poc` for private management and `ge-litellm-poc-runtime` for public inference, both in `us-east1` |
| Key store | Cloud SQL `ge-litellm-poc-pg`, Postgres 16, `db-f1-micro`, Enterprise edition, connector socket only |
| Secrets (Secret Manager) | `ge-litellm-poc-master-key`, `-database-url`, provider keys, and `-config` |
| Service accounts | Gateway, runtime facade, and the `management_client_service_account` output use separate least-privilege identities |
| Image | `litellm_image` in `infra/litellm/gcp/variables.tf`: `us-east1-docker.pkg.dev/<project>/ge/litellm-proxy@sha256:<digest>`, the mirror of ghcr `litellm-database:v1.109.0` (`@sha256:ff314575cdd283ad8385b383c69036ca498cd569a5c3e5c30c29f3fdfb46dee7`) with FastAPI, Pydantic, `pydantic-core`, `typing-inspection`, and `typing-extensions` replaced by `infra/litellm/uv.lock`'s |
| Health | Private gateway `GET /health/liveliness`; public facade `GET /healthz`; unauthenticated management is denied |

How a VM reaches it: `ge-batch-vpc` has deny-all ingress and allow-all egress, so the VM
dials the public runtime facade from its own public address when `GE_GCPBATCH__EXTERNAL_IP`
is set, and otherwise through Cloud NAT (`ge-batch-nat`, one per region in `var.regions`).
The NAT stays declared for the unset case and bills nothing while no VM uses it. Each NAT allocates ports dynamically,
4,096 per VM doubling up to 65,536: the static 64-port default dropped agents' parallel
`api.anthropic.com` connections (thousands a day on 2026-10-01), and doubling from 64 lagged
`npm install` bursts (2026-10-30). A NAT address holds 64,512 ports, so each 15 running VMs in a
region take one address. API and worker control-plane calls use
the private management origin with an audience-bound identity token. Nothing in
this root needs to change for the gateway; a new placement region only needs
its NAT, which the `regions` map already creates.

Settings the API and every worker carry:

```bash
export GE_METER__LITELLM_BASE_URL=$(terraform -chdir=infra/litellm/gcp output -raw gateway_url)
export GE_METER__LITELLM_MASTER_KEY=$(gcloud secrets versions access latest \
  --secret=$(terraform -chdir=infra/litellm/gcp output -raw master_key_secret))
export GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE="$GE_METER__LITELLM_BASE_URL"
export GE_METER__LITELLM_RUNTIME_BASE_URL=$(terraform -chdir=infra/litellm/gcp output -raw runtime_gateway_url)
unset GE_METER__LITELLM_RUNTIME_BASE_URLS
```

The address travels worker → `SecretPayload.gateway_runtime` (Secret Manager,
per job) → VM runner → `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` in the agent
container. A laptop gateway can still serve this lane through a tunnel with the
per-lane map `GE_METER__LITELLM_RUNTIME_BASE_URLS='{"gcpbatch":"https://<tunnel>"}'`.
Without a routable address the platform refuses: at submit
(`gcpbatch refused at submit: gateway address host.docker.internal is not
reachable from GCP Batch VMs; set GE_METER__LITELLM_RUNTIME_BASE_URLS for
gcpbatch`) and again at claim (`environment_configuration`, not retryable),
because retries bypass submit. Operating the gateway itself, including the
three first-apply failures and their fixes: `okf/runbooks/platform-gateway-cloud-run.md`.

## Egress sidecar image

Tasks with a non-public network policy make Harbor start an egress-control
sidecar. The Build images workflow publishes the immutable
`ge/harbor-egress-sidecar:sha-<commit>` with `scripts/build_egress_sidecar_image.py`
and reuses an existing commit tag rather than replacing it. Deploy records that
image's digest in `release.json`; `ge-release.sh` writes it to
`GE_GCPBATCH__EGRESS_SIDECAR_IMAGE`, and the API/worker read the digest. Old
payloads without the key keep the configured `:main` tag.
The VM stages
the image under Harbor's content-addressed name, so nothing is built on the VM
and Docker Hub is never contacted. A manual run of the script is only needed
outside the release chain. Released payloads use the sidecar digest; only the
runner tag and an old payload's fallback `:main` are resolved at launch.

## Quota holds

A `QUOTA_CHECK` stall on the project's own quota is queueing behind sibling
VMs, not absent capacity: the attempt records `quota_held_at`, the placement
budget (`placement_total_seconds`) pauses, and `quota_hold_total_seconds`
(default 4 h) bounds the hold before the attempt fails as
`capacity_unavailable`. Raise `CPUS_ALL_REGIONS` in the console to widen the
wave; the cap (32 vCPUs) allows eight n2-standard-4 VMs at once.

### Source dependency mirror

`google_artifact_registry_repository.source_mirror` stores Docker Hub dependencies
in the `ge-source-mirror` remote repository without an age-based cleanup policy.
Set `GE_RUNNER__SOURCE_IMAGE_MIRRORS` to
`{"docker.io":"us-east1-docker.pkg.dev/<project>/ge-source-mirror"}` on the control
plane. New source-build admissions freeze that address with the approved digest;
existing jobs keep their frozen references. GCP Batch environment and verifier images pull
from Artifact Registry using the runner's existing reader identity. Local Docker
operators must configure their Docker client's Artifact Registry credentials before
enabling this mapping. Local source builds retain credentials only for configured
mirror hosts; worker credentials are not granted to new repositories.
Private GCP Batch mirrors must use the runner's configured Artifact Registry host
and grant its service account read access; this setting does not configure authentication
for another private registry host.

The repository caches requested manifests and layers on first use. Prewarm needed
platforms by pulling the digest from the mirror on Cloud Build; Macs are not part
of this production path. This changes task dependencies, not the platform's
separately pinned BuildKit bootstrap image.
