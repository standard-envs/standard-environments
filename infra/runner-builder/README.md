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

Before activating the event-driven signer, plan `infra/gcpbatch` with
`runner_build_event_instances` naming each existing hostname, its controller and
build service accounts, and deployment. The build account must match the signer's
Cloud Build settings. The current production hostname is
`ge-dev-temporal`. This opt-in creates a provider topic per host and
`ge-runner-build-recovery` for lower-trust worker hints, with one seven-day
subscription per topic per host. Controllers receive subscription-scoped
consume/get grants; each build account receives a host-topic publisher grant, while
the existing worker can publish only to the recovery topic.
Drain builds without host-specific topics before activating the updated signer.
The event stack uses `infra/gcpbatch`'s `project_id`; configure the signer's
`GE_RUNNER_PUBLICATION__CLOUD_BUILD__PROJECT` and the worker's recovery topic in
that same project. The example names `poc.auto.tfvars`' project. Changing the
project requires updating these activation settings together; this stack does
not provision events in a separate Cloud Build project.

Deploy the existing control worker with
`GE_WORKER_BUILD_EVENTS_RECOVERY_TOPIC=projects/PROJECT/topics/ge-runner-build-recovery` and
keep its estate reconcile enabled (300 seconds by default). On the main VM,
`infra/main-vm/compose.yaml` sets the topic on `worker` in the VM's own project, so
its env secret needs no copy. Verify that the worker
publishes a `ge.runner-build.reconcile` hint for the signer's deployment, then set
`GE_RUNNER_PUBLICATION__CLOUD_BUILD__EVENTS_SUBSCRIPTION_PREFIX` to the Terraform
prefix and activate the signer. Its provider subscription suffix comes from the
hostname; the recovery subscription appends `-recovery`. Its existing systemd
`StateDirectory` holds the process lock. Startup verifies both subscription topics
and consume permissions before taking Temporal work.
Neither setting is enabled by a missing value. Builds submitted before this
upgrade lack host routing and must finish before activation. Cross-host retries
with the same trusted build configuration retain the original host topic and rely
on shared recovery or the final snapshot.

Provider notices are wake hints for locally registered owners. They cause no GCS
sidecar writes and coalesce to at most one owner wake per 300 seconds. Reconnect
and newly registered owners fetch an authoritative snapshot when provider
delivery is available; recovery or the deadline also triggers a read. ACK
followed by a crash cannot lose the generation-fenced intent. Shared repair
wakes only active owners, with at most one recovery wake per signer every 300
seconds regardless of publisher-provided identities. Recovery callbacks neither
parse build status nor write GCS sidecars. Each stream has separate flow control;
each permits one outstanding message. The build account can flood its host topic,
delaying notices and incurring Pub/Sub costs; separate recovery still serves active
owners. An early hint remains pending until
the next admission deadline; its one-shot timer ends after that received batch.
Idle recovery creates no timer or reads. With the default worker schedule,
a missed notice is repaired within 300 seconds plus delivery/provider latency
when the worker and signer are healthy. A full subscriber outage retains activity
heartbeats until reconnect or the existing deadline; it does not resubmit builds.
The final provider read is bounded to ten seconds and begins 210 seconds before
the activity deadline, leaving time to cancel and clean up unfinished work.
Cancellation with an uncertain create acknowledgement first checks Cloud Build
directly, even while the subscriber is down. If the build is still absent, the
existing uncertainty wait and deadline lookup remain; it never authorizes a
second create. Duplicate hints cannot authorize or identify a build.

1. Apply the existing `infra/temporal/provision.sh` before granting controller
   impersonation. It creates the separate proxy user and installs the metadata
   firewall. Check that Temporal token requests fail, proxy token requests work,
   and Temporal remains healthy, as described below.
2. Run `grant-controller.sh` as an operator with `PROJECT`,
   `HOST_SERVICE_ACCOUNT` and `CONTROLLER_SERVICE_ACCOUNT` set to those existing
   identities. This changes only their IAM bindings; it runs no Terraform apply.
3. Copy this provisioner to `ge-dev-temporal` and run `sudo bash provision.sh prepare`.
   Register `/etc/ge/runner-builder/ge-read-only.pub` and `harbor-read-only.pub` as
   read-only deploy keys on `standard-envs/standard-environments` and
   `standard-envs/harbor-patches`, respectively. Private Git keys stay on the VM.
   The org must allow deploy keys (Settings, Member privileges); with them off, each
   key authenticates but every fetch fails with "Repository not found".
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
   If another install or `prepare` is running, the provisioner waits for it to
   finish, including any rollback or cleanup.
   The provisioner installs the frozen Python environment and pinned registry
   clients, using the reviewed checkout's `.python-version`, and compiles their
   bytecode, since the signer cannot write it into the release; then it switches the
   release link and restarts the signer. Systemd waits
   for its Temporal worker to start, with a 120-second deadline.
   Before switching the link, the installer copies the prior service unit to
   `/var/cache/ge-runner-release/signer-unit.previous`, keeping a symlinked unit
   as a symlink, after removing any copy a killed run left there. A mask (a
   symlink to `/dev/null`) or a symlink whose target is gone counts as the unit
   and is copied as that symlink. It records in
   `signer-rollback` there the prior link target, whether the unit existed,
   its activity, the running process's systemd `InvocationID`, and every
   symlink to the unit under `/etc/systemd/system` and `/run/systemd/system`
   (wants, requires and alias links). It publishes the record by rename once
   complete.
   If switching the link, installing the unit, reloading systemd, enabling the
   signer or starting it fails, or HUP, INT or TERM arrives meanwhile, the
   installer replays that record. It restores or removes the link. While a unit
   file is present, it stops the signer if the record says it was not running,
   then disables it. It restores or removes the unit file, recreates exactly the
   recorded symlinks and reloads systemd, then restarts the signer only if the
   record says running and names a release link, and the install moved that
   link or replaced the process (its `InvocationID` now differs from the
   recorded one or cannot be read). A signer the install never touched, as
   after a kill before the link moved, keeps serving. With no recorded link a
   restart could not start the signer, so one recorded as running is stopped
   only when its `InvocationID` now differs from the recorded one, meaning the
   install already started the candidate. With the same ID, or when either ID
   could not be read, the running process is left alone. Because the replay
   recreates the symlinks instead of
   running `systemctl enable`, and the unit copy keeps a linked unit as a
   symlink, an enabled, disabled, runtime-enabled, aliased, linked, static or
   masked unit, or one whose symlink target is gone, comes back as it was. A
   runtime mask (a `/dev/null` symlink under `/run/systemd/system`) is not
   recorded.
   A missing unit records the signer as stopped. Otherwise it is recorded
   as stopped only when `systemctl is-active` exits 3
   (inactive, starting, failed or auto-restarting) or 4 (unit unknown). A failed
   query counts as running, which keeps a serving signer up but can start one an
   operator had stopped.
   If the installer was killed or a replay step other than the restart failed,
   the record stays; address the error and rerun this step. Every run, `prepare`
   included, replays a surviving record right after taking the lock, before any
   setup. A failed restart in the replay prints `runner signer rollback restart
   failed` and removes the record, so later runs go on to setup and install.
   The operator must repair a failed rollback restart.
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
managed Cloud Build worker. Installer rollback covers the release link, the unit file
and every symlink to it, and the running state; it does not undo host-tool, IAM or
configuration changes.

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

## Local development uses the production publisher

Local API and job workers use the local Temporal server for evaluation workflows.
Runner-image requests and signed receipt queries use the existing production
publisher instead, through `GE_RUNNER_PUBLICATION__TEMPORAL`. Do not run
`ge_orchestrator.runner_main` or a runner-builder LaunchAgent on the Mac.
The production publisher and managed image build keep running when the Mac is off.

This opt-in connection is for trusted developer/operator checkouts with
intentional production administration access. Hosted Temporal accepts CA-signed
clients without per-client authorization: this certificate can start or cancel
other production workflows. The runner queue routes calls; it does not restrict
the credential's authority. A compromised local API/worker or stolen client key
therefore has that production access. Protect the private client key as an
operator credential; this setup does not grant runner-only access to contributors.

Start `mise run temporal:tunnel` while developing off the tailnet. In the local
`.env`, configure the separate connection and existing recovery-file paths:

Before switching an existing worker to this connection, drain its outstanding
runner preparations: let the requesting jobs finish, or cancel those jobs and
submit new jobs after the switch. Cancelled jobs are not eligible for the built-in
failed-trial retry. Do not cancel their shared build workflows.
A job's saved `runner_image_run_id` belongs to the server that started it;
changing publisher endpoint or namespace does not move that run. The same drain
is required before any later publisher endpoint or namespace change.

```dotenv
GE_RUNNER_PUBLICATION__TEMPORAL__ENDPOINT=localhost:17233
GE_RUNNER_PUBLICATION__TEMPORAL__NAMESPACE=ge-dev
GE_RUNNER_PUBLICATION__TEMPORAL__TLS_SERVER_NAME=ge-temporal
GE_RUNNER_PUBLICATION__TEMPORAL__TLS_CA_FILE=/absolute/local/path/ca.pem
GE_RUNNER_PUBLICATION__TEMPORAL__TLS_CERT_FILE=/absolute/local/path/client.pem
GE_RUNNER_PUBLICATION__TEMPORAL__TLS_KEY_FILE=/absolute/local/path/client-key.pem
GE_RUNNER_PUBLICATION__PUBLIC_KEY_FILE=/absolute/local/path/runner-publication-public.pem
GE_RUNNER_ADMISSION_PRIVATE_KEY_FILE=/absolute/local/path/runner-admission-private.pem
```

`mise run worker` loads the admission private path only into the evaluator worker.
API and catalog processes read public publication trust. Leave the publication
signing private key and managed-build settings out of their runtime environment.
The owner retains matching PEM recovery files in the root checkout's ignored
`.ge-data/runner-publications/{builder,evaluator,trust}` directories. `.env`
contains paths, never PEM values; private files remain mode 0600.

A missing shared image queues a production request. The production publisher
accepts its deployed source or commits merged into trusted `main`; an unmerged
toolchain change cannot request a new production image. Existing images remain
reusable for code changes that preserve the contract. Production leaves the
connection override unset and uses its ordinary hosted Temporal settings.
See [publication protocol and trust](../beast/runner-publications.md).

The non-secret Git checkout and installed environment use umask 022 so the signer
can read and execute them without write access. Setup also repairs earlier restrictive installs within the bare repository, active checkout and managed Python tree, without following nested links outside those trees. known_hosts is root-owned mode
0640 with the signer group; private keys retain mode 0600.

The attended installer registers the exact active checkout and its linked Git
admin directory as safe for the signer Unix user. Git 2.39's shared snapshot
clone checks the admin directory separately. Other repositories remain untrusted.
