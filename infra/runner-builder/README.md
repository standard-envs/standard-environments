# Production runner signer

Production runs `ge-runner-image-builder.service` on the existing
`ge-dev-temporal` VM, separately from the catalog and evaluation workers.
Macs are for local development and recovery files only. No production process
or credential refresh depends on a Mac staying online. This install adds no
VM, network, bucket, registry or Secret Manager container.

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

The existing Temporal provisioner gives Cloud SQL proxy its own
`ge-cloud-sql-proxy` Unix user. The existing nft firewall rejects Temporal's
metadata TCP requests except DNS on port 53, for both IPv4 and IPv6.
Temporal and its UI cannot acquire VM tokens; the proxy and signer keep metadata
access. Their units prevent gaining privileges through setuid programs.
Root, the proxy user and the signer user remain trusted: they can mint controller
tokens. This does not isolate the signer from root or Cloud SQL proxy compromise.

## Install on the existing VM

1. Apply the existing `infra/temporal/provision.sh` before granting controller
   impersonation. It creates the separate proxy user and installs the metadata
   firewall. Check that Temporal token requests fail, proxy token requests work,
   and Temporal remains healthy, as described below.
2. Run `grant-controller.sh` as an operator with `PROJECT`,
   `HOST_SERVICE_ACCOUNT` and `CONTROLLER_SERVICE_ACCOUNT` set to those existing
   identities. This changes only their IAM bindings; it runs no Terraform apply.
3. Copy this provisioner to `ge-dev-temporal` and run `sudo bash provision.sh prepare`.
   Register `/etc/ge/runner-builder/ge-read-only.pub` and `harbor-read-only.pub` as
   read-only deploy keys on `davidbzyk/general-environments` and
   `davidbzyk/harbor-patches`, respectively. Private Git keys stay on the VM.
4. Mint a dedicated client with `infra/temporal/tls.sh client runner-builder DIR`
   against the existing Temporal CA. Install its three files under
   `/etc/ge/runner-builder/tls`, directory mode 0750 and files mode 0640,
   root-owned with group `ge-runner-builder`. The existing CA can replace them
   during certificate renewal; local recovery copies are optional.
5. Install `env.example` as `/etc/ge/runner-builder.env`, root-owned mode 0600.
   Set the existing project, source bucket, distinct build/controller accounts,
   immutable toolchain digest and runner destination. Explicitly configuring the
   same account for both roles refuses startup. Pin both signer secret versions to
   the versions matching main's publication public and admission private keys.
   The current destination is
   `us-east1-docker.pkg.dev/general-envs-poc-20260824/ge-runner-validate-output/batch-runner:main`;
   the main worker uses the same path from `ge-main-control-plane-env`.
6. Put the reviewed seed checkout at `/srv/ge-runner-seed` and run
   `sudo RELEASE=/srv/ge-runner-seed bash infra/runner-builder/provision.sh` there.
   The provisioner installs the frozen Python environment and pinned registry
   clients, using the reviewed checkout's `.python-version`, then switches the
   release link and restarts the signer. Systemd waits
   for its Temporal worker to start, with a 120-second deadline. Startup failure
   restores the prior release link and service unit, then attempts to restart it.
   The operator must repair a failed rollback restart; setup reports failure.
   Activating a different revision retains the current and preceding managed
   checkouts and removes older registered revision worktrees. Reinstalling the
   active revision skips worktree removal, so older registered checkouts remain.
   Both cases prune the configured uv cache. External, custom, symlinked and
   unregistered paths stay untouched. Cleanup failure warns without changing
   activation success.

Boot fetches the configured numeric versions of `ge-runner-publication-private`
and `ge-runner-admission-public` from Secret Manager. Missing, `latest` or malformed
version pins refuse startup before any fetch. Boot validates both Ed25519 PEMs,
derives publication public trust and replaces
`/var/lib/ge-runner-builder/trust/current` only after the complete set is written.
Fetch failure preserves prior trust. An interruption after the atomic switch
preserves the new active generation. Boot removes replaced private generations.
No PEM value appears in an environment variable or log.

For key rotation, pause runner admission and signing, install both matching main
halves and update the signer's explicit version pins, then restart and verify
both sides before resuming launches. Publication and admission secret version
numbers may differ. Do not expect independently created `latest` versions to
coordinate a rollout. Keep recovery copies of the prior pairs until verification.

Image building is automatic and need-driven. The build activity fetches a
requested revision from reviewed `main` into scratch; the managed build worker
executes it. A contract change does not require updating the signer's checkout.
Rare signer application or host-tool updates use the attended provisioner above.
It stops and removes the earlier `ge-runner-release` timer and service before
changing Git state. There is no background signer application updater.

Reviewed `main` is trusted host deployment code. Its frozen installer runs as
root; a malicious merged dependency or build backend can compromise this host,
Temporal and signer trust. Caller-selected runner source executes only in the
managed Cloud Build worker. Installer rollback covers the release link and unit;
it does not undo host-tool, IAM or configuration changes.

## Activation record (2026-10-04)

Initial release `0dab736ba` activated on `ge-dev-temporal`, with both poller types
identifying `35777@ge-dev-temporal`. Review update `b1e3c2fdb` activated as
`37512@ge-dev-temporal`; systemd waited 41 seconds for Temporal worker startup.
Matching signer trust, metadata credential renewal, Cloud Build list access and
private registry inspection passed, with zero service restarts. The main API
was ready and its worker was running with zero restarts. The Mac LaunchAgent
was disabled. These checks started no trial or build; the earlier isolated GCP
acceptance ran both agent and grader successfully with reward 1.0.
The release timer from that initial rollout has since been disabled.

## Check or recover

```sh
sudo systemctl status ge-runner-image-builder temporal-server cloud-sql-proxy
sudo journalctl -u ge-runner-image-builder -n 30 --no-pager
```

Confirm both workflow and activity pollers on namespace `ge-dev`, queue
`ge-runner-images`, identify `ge-dev-temporal`. Check the main VM's
`/health/ready` and Compose worker state/restart count. Registry inspection and
Cloud Build list access must work with the VM/controller identity.

On the Temporal host, make a metadata token request with `curl --noproxy '*'`,
header `Metadata-Flavor: Google`, and `--output /dev/null` to avoid logging tokens.
`http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token`
must fail as `temporal` and return HTTP 200 as `ge-cloud-sql-proxy` and
`ge-runner-builder`. DNS must still resolve as `temporal`. Check the installed
nft rules and `NoNewPrivileges=yes` on Temporal and UI units. These checks do not
launch a trial; completed GCP agent/grader acceptance remains separate.

For rollback, restore `/srv/ge-runner-release` to the preceding reviewed checkout
and restart the signer. Keep the restored unit and checkout together.
IAM, Git keys, mTLS files, environment and trust live on the VM or existing cloud
services; shutting down the operator's Mac affects none of them.

For local development, run `mise run runner-builder` explicitly against the local
Temporal namespace and development keys. Do not enable a Mac LaunchAgent for
production queues. See [publication protocol and trust](../beast/runner-publications.md).

The non-secret Git checkout and installed environment use umask 022 so the signer
can read and execute them without write access. Setup also repairs earlier restrictive installs within the bare repository, active checkout and managed Python tree, without following nested links outside those trees. known_hosts is root-owned mode
0640 with the signer group; private keys retain mode 0600.
