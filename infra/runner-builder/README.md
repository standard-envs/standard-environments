# Production runner signer

Production runs `ge-runner-image-builder.service` on the existing
`ge-dev-temporal` VM, separately from the catalog and evaluation workers.
Macs are for local development and recovery files only. No production process,
credential refresh or release check depends on a Mac staying online.
This install adds no VM, network, bucket, registry or Secret Manager container.

The signer checks requests, prepares Git bundles, submits the existing Cloud Build
job and signs the verified digest. It runs no selected-source code and has no
local Docker daemon. The Docker CLI and buildx only inspect the private registry.
Source execution uses `ge-runner-live-build` on a fresh managed build worker.

The VM's metadata identity impersonates the existing restricted
`ge-runner-live-controller` account using renewable short-lived credentials.
Never copy a laptop ADC file or a service-account key onto the VM.
`grant-controller.sh` gives that existing VM identity Token Creator on the
controller and gives the controller access to the two existing signer secrets.
It does not grant signer-secret access to API, evaluator or managed-build accounts.

## Install on the existing VM

1. Run `grant-controller.sh` as an operator with `PROJECT`,
   `HOST_SERVICE_ACCOUNT` and `CONTROLLER_SERVICE_ACCOUNT` set to those existing
   identities. This changes only their IAM bindings; it runs no Terraform apply.
2. Copy this provisioner to `ge-dev-temporal` and run `sudo bash provision.sh prepare`.
   Register `/etc/ge/runner-builder/ge-read-only.pub` and `harbor-read-only.pub` as
   read-only deploy keys on `davidbzyk/general-environments` and
   `davidbzyk/harbor-patches`, respectively. Private Git keys stay on the VM.
3. Mint a dedicated client with `infra/temporal/tls.sh client runner-builder DIR`
   against the existing Temporal CA. Install its three files under
   `/etc/ge/runner-builder/tls`, directory mode 0750 and files mode 0640,
   root-owned with group `ge-runner-builder`. The existing CA can replace them
   during certificate renewal; local recovery copies are optional.
4. Install `env.example` as `/etc/ge/runner-builder.env`, root-owned mode 0600.
   Set the existing project, source bucket, build/controller accounts, immutable
   toolchain digest and runner destination. The current destination is
   `us-east1-docker.pkg.dev/general-envs-poc-20260824/ge-runner-validate-output/batch-runner:main`;
   the main worker uses the same path from `ge-main-control-plane-env`.
5. Put the reviewed seed checkout at `/srv/ge-runner-seed` and run
   `sudo RELEASE=/srv/ge-runner-seed bash provision.sh` there.
   The provisioner installs the frozen Python environment and pinned registry
clients, then enables the signer and release timer. It leaves Temporal's
   server services unchanged.

Boot fetches `ge-runner-publication-private` and `ge-runner-admission-public`
from Secret Manager. It validates both Ed25519 PEMs, derives publication public
trust and replaces `/var/lib/ge-runner-builder/trust/current` only after the
complete set is written. Failure prevents signer startup and preserves prior
trust. No PEM value appears in an environment variable or log.

`ge-runner-release.timer` checks reviewed `main` every five minutes. It installs
each changed revision with `uv sync --frozen` in a separate checkout, switches the
release link and restarts the signer. Setup failure leaves the serving checkout;
failed startup restores it and skips that failed revision until `main` moves.
A rejection-marker write error is reported but cannot prevent rollback; repair
its state storage before the timer retries that revision. A candidate installed before this provisioner merges
stays pinned until `main` contains the provisioner. Only the serving and previous managed checkouts remain after a successful release.
Boot removes replaced private-key generations. Unit or host-tool changes
require rerunning `provision.sh`; routine Python releases use the timer.
Setup restarts the signer after installing its units. Systemd waits for the
Temporal worker to start before declaring it ready, with a 120-second deadline.
Failed rollback records the rejected revision even when the old service cannot start.

Reviewed `main` is trusted host deployment code. Its frozen installer runs as
root; a malicious merged dependency or build backend can compromise this host,
Temporal and signer trust. The updater does not claim to sandbox that compromise.
Caller-selected runner source executes only in the managed Cloud Build worker.

## Activation record (2026-10-04)

Initial release `0dab736ba` activated on `ge-dev-temporal`. Its workflow and activity pollers
identified `35777@ge-dev-temporal`; receipt storage stays on Beast's dataset queue.
The service fetched the existing matching signer keys, renewed credentials from
VM metadata, listed Cloud Build and inspected the private runner registry.
The signer and release timer are enabled. The main API readiness check passed,
and its worker was running with zero restarts. The Mac LaunchAgent is disabled.
These checks started no trial or build; the earlier isolated GCP acceptance ran
both agent and grader successfully with reward 1.0.

Review update `b1e3c2fdb` activated on the same VM as `37512@ge-dev-temporal`.
The notify service waited 41 seconds for Temporal worker startup. Both poller
types, matching trust, metadata credential renewal, Cloud Build access and
private registry inspection passed again, with zero service restarts.
Nine isolated Linux release/provision checks passed, including an actual
`/dev/full` rejection-marker write failure after its regression failed on prior code.
No build or trial was submitted.

## Check or recover

```sh
sudo systemctl status ge-runner-image-builder ge-runner-release.timer
sudo journalctl -u ge-runner-image-builder -n 30 --no-pager
sudo systemctl start ge-runner-release
```

Confirm both workflow and activity pollers on namespace `ge-dev`, queue
`ge-runner-images`, identify `ge-dev-temporal`. Check the main VM's
`/health/ready` and Compose worker state/restart count. Registry inspection and
Cloud Build list access must work with the VM/controller identity. These checks
do not launch a trial; completed GCP agent/grader acceptance remains separate.

For rollback, restore `/srv/ge-runner-release` to the preceding reviewed checkout
and restart the signer. Stop the release timer while investigating. After repairing a rejected release,
remove `/var/lib/ge-runner-release/failed-revision` to allow an explicit retry. IAM, Git keys,
mTLS files, environment and trust live on the VM or existing cloud services;
shutting down the operator's Mac affects none of them.

For local development, run `mise run runner-builder` explicitly against the local
Temporal namespace and development keys. Do not enable a Mac LaunchAgent for
production queues. See [publication protocol and trust](../beast/runner-publications.md).
