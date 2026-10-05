# Runner publication signing

Runner signing runs on a trusted controller. Every source-selected probe, uv
installation and Harbor wheel backend runs on a fresh managed Cloud Build VM
with its own ephemeral filesystem and Docker daemon. A reusable SSH build
account is insufficient: source can replace its toolchain or mount its host
filesystem through Docker and affect later publications. The private PEM and
controller credentials never enter the managed worker. This layer supplies the
controller, configuration and toolchain recipe; it provisions no cloud resources.

API and evaluation workers verify Ed25519 v2 receipts against an external public
PEM. Labels establish compatibility; the signature authorizes adoption of the
verified immutable digest. Unsigned results and legacy v1 receipts refuse.

Production uses the existing `ge-dev-temporal` VM and existing Cloud Build
resources. Macs are local development and recovery hosts only; no production
process or credential refresh depends on them. The signer fetches its existing
Secret Manager halves at every start and refreshes controller impersonation
from VM metadata. See [production installation and recovery](../runner-builder/README.md).
The protocol and role requirements below also apply to other installations.

## Provision the controller and managed build role

1. Keep the dataset orchestrator and catalog scripts on the catalog host.
   `python -m ge_orchestrator.main` rejects private signing configuration and
   retains `RunnerPublicationWorkflow` receipt storage on the dataset queue.
2. Install the trusted release and frozen environment at `/srv/ge-runner-release`
   on the signing controller. Run `python -m ge_orchestrator.runner_main` as
   `ge-runner-builder`, with no local Docker authority, catalog checkout or
   catalog registry credentials. It serves only `RunnerImageWorkflow` and its
   activity on `GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE=ge-runner-images`; use that
   same queue on API and evaluation workers, separately from the dataset queue.
3. Enable Cloud Build in the configured project/location and provision a private
   source bucket. The controller identity needs Cloud Build create/get/list/cancel,
   permission to act as the dedicated build service account, and create/read/update/
   delete access to staging objects and durable intents, plus Artifact Registry
   Reader on configured runner repositories for independent inspection. Deny the
   controller runner-repository writes. Give the build account
   read access to staged source, logging write access, read access to private base
   and toolchain images, and write access only to configured runner repositories.
   Give it no Cloud Build create, IAM administration, controller impersonation,
   signer-key access or persistent credential/secret access.
4. Use separate Artifact Registry repositories for toolchain images, runner outputs
   and catalog outputs. Image names within one repository are not IAM boundaries.
   Catalog publishing retains its own `GE_API_IMAGE_REGISTRY` and credentials and
   must be denied runner-repository writes. Verify these IAM denials separately;
   configuration and fixtures do not prove deployed permissions.
5. Install `infra/runner-builder/ge-runner-image-builder.service` and fill
   `/etc/ge/runner-builder.env` from the template. All managed execution settings
   are required, including the actual immutable toolchain image digest. There is
   no SSH or local execution fallback. `BUILD_WORK_DIR=/var/cache/ge-runner-builds`
   is the controller's Git-only scratch; systemd makes the release read-only and
   removes local source clones after each activity.

Build and publish the reviewed toolchain once from a trusted release checkout:

```sh
docker buildx build --platform linux/amd64 --file infra/runner-builder/toolchain.Dockerfile --tag REGION-docker.pkg.dev/PROJECT/TOOLCHAIN_REPOSITORY/runner-builder:release --push .
docker buildx imagetools inspect REGION-docker.pkg.dev/PROJECT/TOOLCHAIN_REPOSITORY/runner-builder:release
```

Record the returned immutable digest as
`GE_RUNNER_PUBLICATION__CLOUD_BUILD__TOOLCHAIN_IMAGE=REGION-docker.pkg.dev/PROJECT/TOOLCHAIN_REPOSITORY/runner-builder@sha256:ACTUAL_DIGEST`.
The recipe explicitly installs uv 0.11.32, released 2026-07-23, and reuses the
reviewed Python, Docker CLI and buildx pins from `images/batch-runner/Dockerfile`.
It downloads the exact hash-locked Hatchling and both private-fork uv_build backend wheels from `images/batch-runner/build-backends/` into an immutable wheelhouse. Managed frozen setup and wheel builds use explicit offline/no-index arguments; frozen runtime URLs remain usable. Rebuild and repin this trusted toolchain once when these backend inputs or bootstrap authentication change. It contains no selected Harbor checkout or contract. No image or digest has been
published by these offline checks; replace the template's blank value after
publishing and verifying your image.

The generated configuration ignores selected `cloudbuild.yaml`, ignore files,
credential helpers and user caches. Its only source is a generation-pinned
archive of authorized GE and Harbor Git bundles. The controller checks the
selected static Harbor and rewardkit pins against its deployed private fork URL
before using its Git read credentials to fetch that exact commit. Those
credentials and `.git/config` are absent from the bundles. The worker clones a
bare Harbor mirror and rewrites that exact URL locally, preserving frozen uv
resolution and the original provenance labels without a GitHub credential.

Each managed worker gets fresh HOME, TMPDIR, uv cache and Docker configuration.
The immutable toolchain's trusted bootstrap obtains the dedicated build service
account token from Google's fixed metadata endpoint with `Metadata-Flavor: Google`,
no proxies or redirects, and a bounded request. It requires a nonempty Bearer token
valid for the configured build budget and writes auth for the destination and every digest-pinned Artifact Registry base host derived from the authorized Dockerfile into one ephemeral configuration; each entry uses
`oauth2accesstoken` auth with mode 0600. It runs before selected source and ignores
built-in Docker config, helpers and controller credentials.
Docker is explicitly
bound to the managed worker's local daemon and default context. The access token
is short-lived, not cryptographically restricted to one use; source can exfiltrate
it until expiry. Dedicated least-privilege build IAM remains required.

The worker checks out and confirms the exact requested SHA, probes its contract,
and builds with `--no-push`. Cloud Build's configured `images` push supplies the
service-owned immutable digest. The controller independently inspects that exact
digest's labels, platform and provider bootstrap before signing locally. Each
controller inspection refreshes its own ADC token into a private temporary Docker
configuration below the service's `DOCKER_CONFIG`; cleanup removes it after the
inspection. This authenticates the private registry without credential helpers,
write IAM or copying controller credentials to the managed worker. Source stdout
cannot select the signed digest.

The controller persists invocation identity, source generation, configuration
identity and submission intent before the non-idempotent create API. Retries
rejoin an accepted ID or reconcile its trusted tag and exact configuration; an
uncertain acknowledgement never triggers an immediate duplicate submission.
A later attempt may create a new job only after the prior job is terminal.
Execution is capped at 25 minutes and queueing at 2 minutes, clipped to the
remaining Temporal budget. Polling heartbeats; cancellation targets the exact
accepted ID. Terminal cleanup deletes only its source generation. Configure
bucket lifecycle deletion for abandoned source objects and intents after seven
days, longer than the 45-minute activity retry window. Uncertain acceptance can
require bounded reconciliation before cancellation; managed timeout bounds jobs
when controller connectivity is unavailable.

Set the deployment's `GE_GCPBATCH__RUNNER_IMAGE` consistently on signing, API and
evaluation hosts. Catalog SSH settings are independent of this managed route.

## Build admission and aggregate limits

The evaluator worker authorizes the exact provider, repository, expected contract,
committed source and publication authority with a separate Ed25519 admission key.
Its one-hour signature expires after the 45-minute preparation deadline. The
signer verifies it before registry inspection or managed cloud execution. Public
Temporal credentials cannot mint build permission. Authorization fields do not
change the singleton workflow identity or the existing v2 receipt payload.

A generation-fenced object at `runner-build-admission/admission.json` allows one
globally active build across controller processes. Daily build-count and reserved
runtime limits are opt-in; neither caps builds by default. When configured, each
limit applies to a runner image repository in a rolling 24-hour window, shared
across its datasets. Every attempt records its configured maximum execution time
(at most 25 minutes), including failures; an exact intent retry/rejoin adds no
charge. The window advances automatically. Configured limits must be finite and
positive; they bound submissions and reserved runtime, not exact billing.

A terminal provider response releases the active slot. A later controller can
reconcile an abandoned accepted build or find an unacknowledged submission by its trusted tag only when one exact ID, trusted config,
project/location and unchanged intent generation prove terminal execution; the
ledger's generation and active identity fence release. A caught source preparation,
upload or pre-create checkpoint failure first fences concurrent intent writers
with a `preparation-failed` terminal marker, then releases the active slot. The
rolling build count and reserved runtime stay charged. If that cleanup loses its
acknowledgement, a later controller can release the same slot only after rereading
an unchanged marker for its exact permit, project and location. An unacknowledged
submitting checkpoint, a create timeout or rate-limit response, pre-intent crash or uncertain cancellation
keeps the slot occupied until terminal proof. A definitive create rejection (HTTP
4xx except 408, 429 and 499) uses the same owned-generation fence before releasing
concurrency. Elapsed controller time and an empty tag lookup do not prove that
an uncertain submission finished. Global-slot contention is retryable and adds
no rolling charge; exhausted rolling allowance is permanent. Never put
the admission ledger under source/intent lifecycle deletion, or erase it to bypass
the rolling allowance. Ordinary source objects can keep their separate lifecycle.

Managed uv creates its environment outside selected source, at the path bound
into the shared recipe contract. Both managed uv commands select the trusted
toolchain’s `/usr/local/bin/python3` and disable interpreter downloads; the
recipe binds those arguments, so tracked `.python-version` cannot select another
interpreter. Tracked `.venv` directories and symlinks refuse
before source upload; the controller’s untracked development environment remains
usable.

## Generate and distribute trust

The main VM installs its keys from Secret Manager at boot. Terraform owns four
secret containers, not their PEM versions; key material stays outside state:

| Secret | Recipient |
| --- | --- |
| `ge-main-runner-publication-public` | Main VM API/worker and signer verification |
| `ge-main-runner-admission-private` | Main VM evaluator worker only |
| `ge-runner-publication-private` | Trusted signer only |
| `ge-runner-admission-public` | Trusted signer only |

For an existing VM whose pending Compose mounts require these files, first apply
only `google_secret_manager_secret.runner_trust`. Generate each pair once with
the helper into protected local directories, retain those files for recovery,
and upload each half with `gcloud secrets versions add SECRET --data-file=FILE`.
Never print the PEMs or put their values in shell arguments or environment
variables. Reuse existing matching pairs instead of rotating them during deploy.
The signer secrets receive no main-VM runtime grant. All four containers survive
disabling the VM; only its two access grants follow that switch.

After all four versions exist, inspect the control-plane plan, apply it and run
`sudo google_metadata_script_runner startup` in the same rollout operation.
Check `http://127.0.0.1:8001/health/ready`, the Compose worker's running state and
its restart count before declaring the VM healthy. Boot installs publication
trust root-owned mode 0444 and admission trust UID/GID 65532 mode 0600 in a
mode-0700 directory. It fetches and validates both PEMs before replacing either;
Boot stops an existing release watcher before provisioning; running containers
stay up. Missing or malformed secrets preserve Compose and leave that watcher
stopped. Successful boot restarts it only after all files are installed.
After repairing a failed secret fetch, rerun metadata startup to resume releases.
Main-VM key installation does not start the signer. The existing Temporal VM's
signer service fetches its private publication and public admission halves
before startup from explicit matching secret versions; runtime credentials stay on that VM.
Image contract changes fetch reviewed source for managed builds automatically.
Rare signer application updates use the attended existing-host provisioner.

Create the service account and its key directory on the runner host, then run
the helper as that account from the release checkout:

```sh
sudo install -d -o ge-runner-builder -g ge-runner-builder -m 0700 /etc/ge/runner-builder
sudo -u ge-runner-builder /srv/ge-runner-release/.venv/bin/python /srv/ge-runner-release/infra/beast/runner_publication_keys.py --directory /etc/ge/runner-builder
```

The helper refuses to overwrite either file and prints only paths and the
public-key SHA-256 fingerprint. Keep the private file mode 0600 and the directory
mode 0700, readable only on the trusted runner host by its service identity.
Do not copy the private key to Beast's catalog service, API, evaluation worker,
VM runner, container image or Temporal configuration. No key value belongs in
an environment variable or log.

Set these paths in `/etc/ge/runner-builder.env`:

```dotenv
GE_RUNNER_PUBLICATION__PUBLIC_KEY_FILE=/etc/ge/runner-builder/runner-publication-public.pem
GE_RUNNER_PUBLICATION__SIGNING_KEY_FILE=/etc/ge/runner-builder/runner-publication-private.pem
```

Upload only the public PEM as `ge-main-runner-publication-public` for the VM and
install the same public PEM on the catalog host. VM boot installs its public PEM
from Secret Manager under `/etc/ge/runner-publications` with mode 0444.

The main-VM Compose definition mounts that dedicated public directory read-only
into API and worker and sets their verification path. A missing directory
refuses mounting; a missing PEM refuses trust verification. Set the catalog service's public path in its stable
`~/.config/ge/orchestrator.env`; omit the private-key setting there. Local stacks
set their public trust and production runner connection in `.env` as described in
[local development routing](../runner-builder/README.md#local-development-uses-the-production-publisher). They run no local signer or managed build.

Generate the separate admission pair once and upload its private PEM as
`ge-main-runner-admission-private`. Retain its public PEM in
`ge-runner-admission-public` for the signer. The hosted
worker runs as UID/GID 65532:65532; boot installs its private PEM from Secret
Manager with that ownership, directory mode 0700 and file mode 0600. The worker
mounts that dedicated directory read-only, so atomic file replacement at boot is
visible to running containers.

For a native evaluator, generate the admission pair in its protected key directory
and install the private PEM with the evaluator's runtime UID/GID, directory mode
0700 and file mode 0600. The helper refuses to replace either existing key.
A read-only mount preserves ownership; a root-owned private file is unreadable
by the hosted worker. In the evaluator's runtime environment, set:

```dotenv
GE_RUNNER_PUBLICATION__ADMISSION_SIGNING_KEY_FILE=/etc/ge/runner-admission/runner-admission-private.pem
```

Copy only `runner-admission-public.pem` to the signing controller and install it:

```sh
sudo install -o ge-runner-builder -g ge-runner-builder -m 0444 /path/to/copied-runner-admission-public.pem /etc/ge/runner-builder/runner-admission-public.pem
```

In `/etc/ge/runner-builder.env`, set the separate verification path:

```dotenv
GE_RUNNER_PUBLICATION__ADMISSION_PUBLIC_KEY_FILE=/etc/ge/runner-builder/runner-admission-public.pem
```

The evaluator also needs the publication public PEM configured above. The signer
gets no admission private key. The hosted control-plane processes share the VM
runtime service account: API and identity-sync can retrieve the admission private
secret using that identity. Only worker mounts its directory. This is a trusted
VM boundary, not per-process cloud credential isolation; the VM cannot retrieve
the publication private key. Keep the independent catalog host denied both
private secrets.
Only the main-VM `worker` service mounts the admission private directory, read-only
with host-path creation disabled. Complete both key distributions before starting
the signer: startup checks both public authorities before connecting to Temporal.
Set `GE_RUNNER_PUBLICATION__CLOUD_BUILD__MAX_BUILDS_PER_DAY` or
`GE_RUNNER_PUBLICATION__CLOUD_BUILD__MAX_RESERVED_RUNTIME_SECONDS_PER_DAY` only
when a daily cost ceiling is wanted; omit both for uncapped daily builds.
Provision these files and restart the roles together before enabling preparation.

Missing, malformed, mismatched or permissive private key files refuse runner
startup. Missing public trust refuses preparation before launch attempts.
A verified existing receipt remains reusable across code-only revisions. The
recipe epoch binds runner Docker instructions, the build script's static local
imports, and ge-core/workspace-dependency backend configuration and custom hooks.
Managed probe/build steps synchronize only ge-core without dev dependencies.
Unsupported backend paths, dynamic metadata/loaders and backend environment
overrides refuse. The controller also refuses root `uv.toml` and Python startup
modules (`sitecustomize` and `usercustomize`) in repository import roots before
submitting a build; recipe evaluation applies the same refusal. Ordinary Python
comments, formatting, unimported job code and
catalog-only Dockerfile edits preserve the epoch. A receipt for a changed
executable epoch cannot authorize its image after a clean-source revert.
For a new build, the deployed revision is authorized directly. Other requested
revisions must belong to `main` fetched from the release checkout's configured
`origin`; the request cannot select a remote or ref. Fetches and ancestry checks
run only in disposable build scratch, keeping the release checkout read-only.
Give the builder read access to that trusted origin and protect its `main`
branch: merged code is allowed to execute only on fresh managed workers.
Unmerged revisions refuse before checkout or toolchain execution; origin outages
retry without weakening authorization. After provisioning and restart, future
merged toolchain changes build automatically without updating the builder's
release checkout for every image contract change.

## Rotate trust

Generate a new pair in another stable directory. Distribute its public file,
update only the runner builder's private/public paths, and restart the processes
as one coordinated rollout. Keep the old pair until rollout finishes; do not
replace files in place while processes run. Workflow identities include the
public-key fingerprint, selecting a new v2 build/publication namespace and a
fresh signed build. The runner contract and contract tag do not change for
code-only commits or key rotation.

Host authority and credential scope follow the [Docker security boundary](https://docs.docker.com/engine/security/), [Docker environment precedence](https://docs.docker.com/reference/cli/docker/), [Artifact Registry repository IAM](https://docs.cloud.google.com/artifact-registry/docs/access-control).

Deploy the web bundle before enabling the API/worker preparation stage. Updated
clients retain rows when a later API adds an unknown stage; already open tabs
running the old closed schema must reload before they observe `preparing_runner`.
The migration validates the expanded wait constraint after releasing its DDL
lock; apply it before starting workers that retain preparation holds.

Automatic evaluation holds and launch readiness use the dedicated runner publisher.

## Execution boundary verification

Before enabling automatic preparation, verify the managed toolchain digest,
private-base pulls, build-service-account registry auth and restricted service-account IAM
with a controlled build. The offline fixtures validate generated instructions,
real Git bundle provenance, actual frozen uv URL rewriting, retry checkpoints,
and independent fresh worker state; they do not attest deployed VM isolation,
network policy, quotas or runtime availability.

Provider references: [fresh VM lifecycle](https://docs.cloud.google.com/build/docs/overview),
[explicit build service accounts](https://docs.cloud.google.com/build/docs/securing-builds/configure-user-specified-service-accounts),
[regional create API](https://docs.cloud.google.com/build/docs/api/reference/rest/v1/projects.locations.builds/create),
[Cloud Build metadata access tokens](https://docs.cloud.google.com/docs/authentication/rest),
and [uv release history](https://github.com/astral-sh/uv/blob/main/changelogs/0.11.x.md).

Catalog startup refuses configuration for either the publication signing private key or the evaluator admission private key before connecting or constructing activities. Build execution and admission recovery share one exact provider-config identity rule; the ledger does not import the executor.
