# Runner publication signing

Runner signing runs on a trusted signer host; source builds run on a separate
keyless host with its own Docker daemon and runner-only registry identity. Catalog `build.sh` is arbitrary source execution: it must have neither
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
2. Provision a trusted signing host and a separate keyless Docker build host.
   Install the release checkout at `/srv/ge-runner-release` and sync its frozen
   environment. Run `python -m ge_orchestrator.runner_main` on the signing host as
   `ge-runner-builder`; this worker serves only `RunnerImageWorkflow` and
   `runner_image_prepare`. It validates the signing key pair before polling.
   Do not install a catalog checkout, catalog build service, catalog SSH access,
   or catalog Docker credentials on this host.
3. Give the runner-build identity write access only to the configured runner
   repositories. Give the catalog identity access only to separate dataset
   repositories. For GCP, use distinct Artifact Registry repositories: an image
   name within one repository is not an IAM boundary. Set an explicit
   `GE_API_IMAGE_REGISTRY` on the catalog service; protected catalog publishing
   refuses the configured GCP runner repository, its child paths and ancestors.
   Endpoint ports do not change Artifact Registry repository IAM identity.
   Verify both the key-read denial
   and runner-repository push denial from the catalog host before enabling it.
4. Install the system service template
   `infra/runner-builder/ge-runner-image-builder.service` on the runner host and
   its environment from `infra/runner-builder/env.example` at
   `/etc/ge/runner-builder.env`. The signing account needs SSH access to the remote build account,
   and must have no local Docker access. The template's filesystem guards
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
`GE_GCPBATCH__RUNNER_IMAGE` consistently on the signing, API and evaluation hosts.

Runner Docker selection uses `GE_RUNNER_PUBLICATION__DOCKER_HOST`, independently
of catalog `GE_API_IMAGE_BUILD_HOST`. Signing requires an explicit remote SSH build host; inherited `DOCKER_HOST`
and `DOCKER_CONTEXT` cannot redirect it.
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

Host authority and credential scope follow the [Docker security boundary](https://docs.docker.com/engine/security/), [Docker environment precedence](https://docs.docker.com/reference/cli/docker/), [Artifact Registry repository IAM](https://docs.cloud.google.com/artifact-registry/docs/access-control).

Deploy the web bundle before enabling the API/worker preparation stage. Updated
clients retain rows when a later API adds an unknown stage; already open tabs
running the old closed schema must reload before they observe `preparing_runner`.
The migration validates the expanded wait constraint after releasing its DDL
lock; apply it before starting workers that retain preparation holds.

This stack layer provides the publisher. Automatic evaluation holds and launch readiness are enabled by the later worker and API layers.

## Signer and source execution hosts

Keep the private PEM and signing worker on a host without local Docker authority.
Set an explicit `ssh://` runner Docker target on a different host; local, loopback,
unspecified and non-SSH targets refuse signing startup. Hostname targets still
require operator-verified DNS and physically separate hosts. Provision the remote build account
with its own HOME, uv, Git, Docker Engine at `unix:///var/run/docker.sock` and
runner-only registry credentials,
and a writable `/var/cache/ge-runner-builds`; install SSH trust on the signer
host without forwarding an agent or copying SSH credentials. Do not place the
publication private key on the remote host or in its Docker daemon.

The signer authorizes the source before transferring a Git bundle containing
objects and the selected HEAD, never `.git/config` or host credentials. The
remote account checks out and confirms the exact requested SHA, then runs the
contract probe and entire build, including source-selected Harbor wheel backends.
Both remote phases use a private `TMPDIR` inside allocated scratch and require
the authorized checkout directory before execution. Their clean environment fixes
`DOCKER_CONTEXT=default` and `DOCKER_HOST=unix:///var/run/docker.sock`, preserving
the remote account's Docker config for registry credentials while ignoring saved contexts.
The signer verifies the pushed digest and signs locally; temporary remote source
is removed afterward. Provision and verify key-read denial before enabling this
role; this source template does not provision either host.
