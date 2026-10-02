# Runner publication signing

Runner signing runs on a dedicated trusted build host, Docker daemon and registry
identity. Catalog `build.sh` is arbitrary source execution: it must have neither
access to the private PEM nor permission to write runner repositories. Separate
processes, Unix users or mode 0600 on a shared Docker host do not establish this
boundary. Docker control on that host can expose its files and alter its builds.
Production host and IAM provisioning are required before enabling signing; this
PR provides source roles and deployment templates, and applies neither.

The API and evaluation worker verify Ed25519 receipts against a public PEM
outside Temporal. The dedicated builder signs clean, committed runner builds
with a private PKCS8 PEM. OCI labels establish compatibility; signed v2 receipts
authorize automatic replacement adoption. This authenticates build provenance,
rather than signing an OCI image. Legacy strings and unsigned v1 results refuse.

## Provision the two build roles

1. Keep Beast's dataset orchestrator on its catalog build host. Run
   `python -m ge_orchestrator.main` there with public trust only. Its startup
   refuses a configured private signing key. It serves dataset workflows and
   the retained `RunnerPublicationWorkflow`, which stores receipts without a key.
2. Provision a separate trusted runner-build host with its own Docker daemon.
   Install the release checkout at `/srv/ge-runner-release` and sync its frozen
   environment. Run `python -m ge_orchestrator.runner_main` there as
   `ge-runner-builder`; this worker serves only `RunnerImageWorkflow` and
   `runner_image_prepare`. It validates the signing key pair before polling.
   Do not install a catalog checkout, catalog build service, catalog SSH access,
   or catalog Docker credentials on this host.
3. Give the runner-build identity write access only to the configured runner
   repositories. Give the catalog identity access only to separate dataset
   repositories. For GCP, use distinct Artifact Registry repositories: an image
   name within one repository is not an IAM boundary. Set an explicit
   `GE_API_IMAGE_REGISTRY` on the catalog service; protected catalog publishing
   refuses all configured GCP and enabled AWS runner scopes, their child paths
   and ancestors, including AWS images hosted in Artifact Registry. For AWS,
   grant the builder the configured enabled-region ECR repositories and deny
   those repositories to the catalog identity. Verify both the key-read denial
   and runner-repository push denial from the catalog host before enabling it.
4. Install the system service template
   `infra/runner-builder/ge-runner-image-builder.service` on the runner host and
   its environment from `infra/runner-builder/env.example` at
   `/etc/ge/runner-builder.env`. The account needs Docker access on this dedicated
   host; treat that access as host authority. The template's filesystem guards
   are defense in depth, not isolation from catalog Docker on a shared host.

Set `GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE=ge-runner-images` consistently on
API, evaluation workers and the runner builder. It must differ from the dataset
queue. Runner builds route to this queue; receipt storage stays on the dataset
queue so existing retained v2 publication histories continue to answer queries.
A missing runner worker cannot release preparation or consume a launch attempt.

Set `GE_RUNNER_PUBLICATION__BUILD_WORK_DIR=/var/cache/ge-runner-builds` on the
dedicated builder, as the environment template specifies. Systemd creates this
directory with `CacheDirectory=ge-runner-builds`; the service can write it while
`ProtectSystem=strict` keeps `/srv/ge-runner-release` read-only. Clean clones and
build scratch use this configured directory and are removed after the activity.

The builder also needs the deployment's existing provider configuration:
`GE_GCPBATCH__RUNNER_IMAGE` for GCP and the enabled `GE_AWSBATCH` estate for AWS.
When AWS is enabled, copy the exact existing API/worker `GE_AWSBATCH` JSON into
the builder environment, replacing the template's disabled default.
It authorizes only that provider's configured repositories; disabled regions
cannot authorize a destination. The activity's actual workflow ID must match
its request-derived provider, repository, contract and verification authority.
Invalid destinations or workflow IDs refuse before registry inspection.

Runner Docker selection uses `GE_RUNNER_PUBLICATION__DOCKER_HOST`, independently
of catalog `GE_API_IMAGE_BUILD_HOST`. Unset selects the dedicated runner host's
local daemon; inherited `DOCKER_HOST` and `DOCKER_CONTEXT` cannot redirect it.
A configured runner Docker host also requires `GE_API_IMAGE_BUILD_HOST` to name
the existing catalog SSH host; missing comparison input refuses at startup.
An explicitly shared catalog/runner SSH target refuses at runner startup.
Use a separate runner Docker config and registry identity even with SSH Docker;
never point it at the catalog daemon. Configuration checks do not prove host or
IAM separation; retain the provisioning and denial-test evidence separately.

## Generate and distribute trust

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

Copy only the public PEM to the main VM and catalog host. On the main VM:

```sh
sudo install -d -o root -g root -m 0755 /etc/ge/runner-publications
sudo install -o root -g root -m 0444 /path/to/copied-runner-publication-public.pem /etc/ge/runner-publications/runner-publication-public.pem
```

The later main-VM deployment layer must mount that exact public file read-only
into API and worker, set their verification path and refuse a missing host
file before enabling receipt verification. This publisher layer does not add
those Compose mounts. Set the catalog service's public path in its stable
`~/.config/ge/orchestrator.env`; omit the private-key setting there. Local stacks
set their public path in each runtime environment and use a separate runner role.

Missing, malformed, mismatched or permissive private key files refuse runner
startup. Missing public trust refuses preparation before launch attempts.
A verified existing receipt remains reusable across code-only revisions.
For a new build, the deployed revision is authorized directly. Other requested
revisions must belong to `main` fetched from the release checkout's configured
`origin`; the request cannot select a remote or ref. Fetches and ancestry checks
run only in disposable build scratch, keeping the release checkout read-only.
Give the builder read access to that trusted origin and protect its `main`
branch: merged code is allowed to execute with the builder's signing authority.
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

Host authority and credential scope follow the [Docker security boundary](https://docs.docker.com/engine/security/), [Docker environment precedence](https://docs.docker.com/reference/cli/docker/), [Artifact Registry repository IAM](https://docs.cloud.google.com/artifact-registry/docs/access-control), and [ECR repository policies](https://docs.aws.amazon.com/AmazonECR/latest/userguide/repository-policies.html).

Deploy the web bundle before enabling the API/worker preparation stage. Updated
clients retain rows when a later API adds an unknown stage; already open tabs
running the old closed schema must reload before they observe `preparing_runner`.
The migration validates the expanded wait constraint after releasing its DDL
lock; apply it before starting workers that retain preparation holds.

This stack layer provides the publisher. Automatic evaluation holds and launch readiness are enabled by the later worker and API layers.
