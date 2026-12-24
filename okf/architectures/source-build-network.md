---
type: architecture
title: "Source-Build Networking"
description: "The build-time network policy a source task declares in task.toml, and the proxy and packet rules that hold BuildKit to it."
resource: "packages/ge-core/src/ge_core/harbor/source_network.py"
tags:
  - architecture
  - source-builds
  - egress
  - buildkit
timestamp: "2026-11-12T03:50:06Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/harbor/source_network.py"
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/src/ge_core/harbor/source_client.py"
  - "packages/ge-core/src/ge_core/harbor/host_companions.py"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - "scripts/build_egress_sidecar_image.py"
verified:
  by: "claude/allowlist-build-registry"
  at: "2026-10-10T23:56:32Z"
  method: "Read both passages against BuildNetwork.start, _builder_rules, driver_options and build_args and TaskImageBuilder.__init__; test_real_run_steps_cannot_reach_the_daemons_registry_hosts passes split and its shared-port control lets RUN reach Docker Hub; in host worker mode the split RUN step could not reach its own port, which is why bridge is set. The rest of the note was not re-read. Earlier: Read that paragraph against TaskImageBuilder.__init__ (daemon_policy) and source_network.registry_fetch_policy; test_an_allowlist_without_registry_hosts_still_fetches_approved_bases fails before the change and passes after. The rest of the note was not re-read. Earlier: Attestation only (local image platform review fixes, 2026-10-06): image_build.py gains one three-line comment in _dependency_platform and no behaviour; searched each note for --platform, per-stage and selector. per-task-image-builds.md's platform paragraph already states the intersection the comment sits in; the other notes name none of it. The bodies were not otherwise re-read. Earlier: Latest #678 review: read this note against registry_fetch_policy; approved non-Docker-Hub authorities with port 80 or 443 supply a DNS-only proxy hostname without changing their immutable approval. Docker Hub references must omit explicit ports, because the resolver does not map a port-qualified authority to registry-1.docker.io; refusal precedes builder allocation. Other ports remain refused. Earlier broad verification and Docker evidence below remains historical. Latest #678 check: read this note and registry_fetch_policy; immutable image references select exact public registry transport hosts, with only Docker Hub receiving its fixed token/blob host set. Offline RUN behavior remains separate from approved base fetches. All 593 converter/image-source/task-build/source-network checks pass (16 Docker cases excluded). Earlier local Docker evidence below was not rerun; hosted acceptance remains pending. Moved from docs/source-build-network.md (2026-10-03). Read against source_network.py in full (mode none or allowlist, exact lowercase hostnames, at most 128 hosts, the internal network, containers started with --network none, nft rules loaded before attach, proxy port, 80/443 only, the denied IPv4 and IPv6 ranges, UDP 53 to 127.0.0.11) and source_client.py in full (BUILDKIT_NO_CLIENT_TOKEN, host-scoped credentials, metadata token refresh with a ten-second timeout). retry_policy.py has the task_image_build_setup_failed row. The cleanup-journal and token-channel paragraphs and the validation counts were carried over without a re-read or a re-run."
  details: "RUN egress kept narrow (2026-10-10): the allowlist paragraph now says RUN steps never reach the registry hosts the builder adds for the daemon, and the enforcement section says the proxy listens on a daemon port and a RUN port, OUTPUT and FORWARD each reach one, and RUN workers run on BuildKit's bridge network. Earlier: Allowlist registry fetches (2026-10-10): the example lists only package hosts, and the paragraph after it says the builder adds approved bases' registry transport hosts in both modes and that allowlist RUN steps can reach them. Earlier: Attestation only (local image platform review fixes, 2026-10-06): no note text changes; image_build.py changed only by a comment. Earlier: Local Skill2Env follow-up (2026-10-04): reviewed registry_fetch_policy and TaskImageBuilder against the explicit RUN network option, withheld proxy arguments, exact immutable approvals and offline frontend refusal. Two real Docker cases passed: both role recipes fetch their pinned base and assert no external routes/public TCP; removing only --network none fails those same recipes. The original builder fails base resolution; the original unit contract fails two cases with its existing allowlist control passing. 190 non-Docker source/network/builder checks passed. This is local build evidence, not a completed app conversion. Review fix (2026-10-03): covers the path this note had under docs/, so ge-okf impact maps a file re-created there to this note. Docs folded into okf (2026-10-03): the legacy page becomes this note; text unchanged apart from the title and the link to source image approval."
  status: pass
stale_after: "2027-03-30T00:00:00Z"
related:
  - "okf/architectures/source-image-approval.md"
  - "okf/runbooks/dataset-image-readiness.md"
  - "okf/architectures/two-vm-gcp-batch.md"
depends_on: []
covers:
  - "packages/ge-core/tests/test_task_image_build.py"
implements: []
supersedes: []
---

# Source-Build Networking

Source builds need an explicit build policy, separate from Harbor's runtime
network policy. Package downloads may be permitted during a build while the
finished task has no runtime network access.

```toml
[metadata.ge.build_network]
mode = "allowlist"
allowed_hosts = ["dl-cdn.alpinelinux.org"]
```

List the package hosts the recipe actually needs. The builder adds the registry
transport hosts of the approved bases (`registry_fetch_policy`) for the daemon in
both modes, so a task need not list them; when a build moves an oversized mirrored base
back to its approved registry ([source image approval](source-image-approval.md)), the
daemon list is rebuilt for that registry. `RUN` steps never reach those hosts unless
the task lists them: in `allowlist` mode they use their own proxy port, which allows
the task's hosts, their companions and, for a task image build,
`BUILD_PLATFORM_HOSTS`. Entries are exact lowercase DNS names: no wildcards, IP literals,
URLs, custom ports, or implicit subdomains. Only TCP ports 80 and 443 are allowed.
Private and special IP destinations remain forbidden even for an approved name.
A host with a reviewed companion row (`ge_core/harbor/host_companions.py`) brings its
companions into the proxy's matchers for redirects, downloads and changes to default
package hosts. `astral.sh` sends the uv installer to `releases.astral.sh`.
Tasks list `archive.kali.org`, but apt reads `http.kali.org`, which redirects each file to a
mirror; that host and the six mirrors seen from the nine gcpbatch regions on 2026-12-20
follow `archive.kali.org` (job 89c847d2's build got a 403 on `http.kali.org`). The proxy
matches whole hosts, so a step can also fetch the other distributions those mirrors carry.
The script from `sh.rustup.rs` downloads Rust binaries from `static.rust-lang.org`, and the
cargo it installs reads `index.crates.io` and `static.crates.io`; a task that lists
`deb.nodesource.com` also reaches `nodejs.org`, where node-gyp fetches headers for a native
module with no prebuilt;
`nvm install` reads the version list on `iojs.org` as well as the one on `nodejs.org`, so
`nodejs.org` brings `iojs.org` (one agent install, with `iojs.org` dropped, took 352 s of
Harbor's 360 s setup limit on 2026-12-23). Every offered harness's setup list names
`nodejs.org`, so those lists now carry `iojs.org`; setup hosts join the environment's
allowlist, so the agent's run reaches it too unless the task sets its own agent-phase
policy. A task whose own build list names `nodejs.org` now reaches `iojs.org` during its
image build, on the daemon and `RUN` ports. NodeSource's row stops at `nodejs.org`, so a
build whose list names neither host reaches no `iojs.org`, and no row expands a task's
runtime `allowed_hosts`;
the PyTorch CPU index at `download.pytorch.org` names wheels on `download-r2.pytorch.org`.
Gradle 8.7 distributions from `services.gradle.org` and `downloads.gradle.org` redirect via
`github.com` to `release-assets.githubusercontent.com`, so each row carries both hosts. A
task listing either Gradle host gains host-wide access to both through the proxy's matchers.
Alpine 3.25 names `cdn.alpinelinux.org` directly in `/etc/apk/repositories`.
Listing the previous default, `dl-cdn.alpinelinux.org`, grants host-wide access to
both hosts for the build daemon and `RUN`. Listing the new host alone grants no
access to the old one. Independently of the build policy, every offered harness's
setup list includes both because `INSTALLER_HOSTS` includes the old host.
The runner can withhold that list when the agent CLIs are already in the image.
`go.dev`'s row holds `proxy.golang.org` and `sum.golang.org`, which the `go` it installs
reaches on its first build (job 37f0ec2b). `playwright.azureedge.net` (older Playwright's
browser CDN) and `cdn.playwright.dev` (newer Playwright's FFmpeg path) each 307 to
`playwright.download.prss.microsoft.com`, so both rows hold it (job 552a20aa). Neither
`go.dev`, `proxy.golang.org` nor `cdn.playwright.dev` brings `storage.googleapis.com`,
although `proxy.golang.org` sends module and toolchain zips there with a 302 and
`cdn.playwright.dev` sends Playwright's Chrome for Testing download there with a 307
(job d25e6d04); Microsoft's host does not serve Chrome for Testing (400). That
hostname serves every Cloud Storage bucket, and a host allowlist cannot narrow a CONNECT to
one bucket path, so a task that needs it lists it in `allowed_hosts`, where the task's
approval shows it. `registry.gitlab.com`'s row (#1483) still carries it, because GitLab serves
image layers to GCP callers from there, so a task listing that registry also gives its RUN
steps every bucket.
Agent CLI installers that a task image runs itself download from a second host. A
harness's `installers` field in `REVIEWED_HOSTS` names its install script's host. A task
image build (`platform_hosts`) that lists one also reaches that
harness's setup hosts, minus the shared installer hosts and the bucket hosts in
`SHARED_STORAGE_HOSTS`, today `storage.googleapis.com` (`_with_installer_hosts` in
`source_network.py`), so a new CLI or bucket host needs only a registry line.
The rows live in `reviewed_hosts.py`, which imports nothing that loads code. Source builds
read them through `source_network` in the API and worker, and in the Batch runner's per-job
ge-core code; the runner image carries no ge-core, so its recipe omits this registry.
`chatgpt.com` and `releases.openai.com` are listed for Codex and add no host to a build, since
Codex's setup hosts are all shared installer hosts.
`antigravity.google`, `claude.ai` and `cursor.com` are listed too, adding one host each:
the agy installer's manifest on the
`antigravity-cli-auto-updater-974169037036.us-central1.run.app` updater (refused in job
08cdb18a), `downloads.claude.ai` and `downloads.cursor.com`. They are not companions, so no
agent's setup hosts change. agy's release bucket on `storage.googleapis.com` is still the
task's to list, and a task listing `claude.ai` only for sign-in also gets
`downloads.claude.ai` in its build.
`github.com` sends an archive, tarball or zipball to `codeload.github.com`, a release download to
`release-assets.githubusercontent.com` and a `/raw/` link to `raw.githubusercontent.com`; every
harness lists all three already, so no agent's setup hosts change. `huggingface.co` sends a
`resolve` of an LFS or Xet file to the CDN of the caller's cloud, and an `hf_xet` client first
asks `cas-server.xethub.hf.co` for the file's layout, so its row holds `cas-server.xethub.hf.co`
and `us.aws.cdn.hf.co` (both reached by a real `hf_hub_download`, a 548 MB file included) and
`us.gcp.cdn.hf.co` (a GCP Batch build passed with it and failed without it). That client never
reached `transfer.xethub.hf.co` or `cdn-lfs-us-1.hf.co`, which Hugging Face's firewall page also
lists; the `eu.aws` and `eu.gcp` names did not resolve on 2026-11-10. A non-LFS file stays on
`huggingface.co`, and with `HF_HUB_DISABLE_XET=1` a client needs no `cas-server` call.
A registry's row names the token and layer hosts its pulls are sent to; `ghcr.io`, for one,
serves layers from `pkg-containers.githubusercontent.com`. `quay.io`, `public.ecr.aws`,
`nvcr.io`, `mcr.microsoft.com`, `registry.k8s.io` and `registry.gitlab.com` have rows too, and
`gcr.io` needs none because it serves its own layers. `mcr.microsoft.com`, `registry.k8s.io`,
`public.ecr.aws` and `registry.gitlab.com` send each caller to hosts near it, so their rows hold
what a build in each of the nine gcpbatch placement regions (Cloud Build) and an East-coast Mac
were sent to on 2026-11-05. The
declared policy, its approval and the bundle digest are unchanged; only the matchers the
proxy loads (daemon and RUN ports alike) and the agent setup hosts derived in
`harness_hosts.py` carry the companions. A row needs an observed first-party redirect,
installer download, official package index's first-party distribution link, or first-party
replacement of a default package host.
`BUILD_PLATFORM_HOSTS` (`dl.google.com`, `deb.nodesource.com`, the inferred
`node-precompiled-binaries.grpc.io`, and `huggingface.co` with its Xet and CDN companions,
added after job ec82b840's build got a 403 loading a tokenizer its task did not list, and
PyPI's `pypi.org` and `files.pythonhosted.org`, added on 2026-12-19 after job 66a7de08's
`uv tool install` from GitHub could not fetch setuptools its task did not list) joins
the proxy's matchers for every allowlist-mode
source build and adds nothing to an agent's setup hosts, which reach PyPI already through
`INSTALLER_HOSTS`; `mode = "none"` builds stay offline. The Hub is
third-party public content that build steps reach without credentials, unlike
`storage.googleapis.com`, which serves every customer's bucket and so stays the task's to list. Only
`TaskImageBuilder` turns on `BuildNetwork(platform_hosts=True)`, and an offline task
builds without this network at all (below). `TaskImageBuilder` is the only builder of this
network since Skill2Env's creator was removed on 2026-11-21.

An approved package host is trusted to serve content; this is not TLS interception
or a guarantee that a third-party package server itself has immutable content.

Use `mode = "none"` with omitted or empty `allowed_hosts` to keep Dockerfile
`RUN` instructions offline. The daemon may fetch only approved immutable image
references, held to them by the source policy rather than by this network. For allowlist
tasks those fetches go through a registry-only public-address allowlist. Docker Hub uses its
exact registry, token and blob transport hosts; another approved registry gets its
companion row's token and layer hosts, and nothing more. Non-Docker-Hub registry authorities may name port 80 or 443; the proxy policy receives only the DNS hostname and preserves the exact image approval. Docker Hub references must omit explicit ports; other registry ports are refused as well. Shared validation also rejects offline RUN network flags other than none. External frontends are refused for
offline builds. Missing and unsupported policies fail admission and builder
startup. Since 2026-12-21 an offline task builds on the daemon's `default` builder with
`--network none`, without the internal network, proxy or `docker-container` builder below
([ADR-0071](../adrs/adr-0071-offline-task-builds-on-dockers-builder.md)). Its bases
are then pulled by the daemon on the VM's own network, still held to their approved digests
by the same source policy, and a verifier recipe `FROM` the task image reads it by its
build tag, which that policy allows. Image approval remains independently required; see
[source image approval](source-image-approval.md).

## Enforcement boundary

Each builder owns an internal Docker network and two containers made from the
pre-staged trusted Harbor egress image. They begin with `--network none`. Packet
rules are installed before network attachment; the allowlisted proxy is ready
before BuildKit starts. The BuildKit daemon shares the restricted network
namespace. Both its OUTPUT and its nested workers' FORWARD paths permit only the
owned proxy socket. In `allowlist` mode the proxy listens twice: OUTPUT may reach
only the daemon's port (the task's hosts plus approved registries) and FORWARD only
the `RUN` port (the task's hosts); both ports add companions and, for a task image build,
`BUILD_PLATFORM_HOSTS`; BuildKit then runs `RUN` workers on its bridge
network (`--oci-worker-net=bridge`), so their traffic crosses FORWARD rather than
sharing the daemon's OUTPUT path. Proxy variables make supported downloads work; removing or
replacing those variables does not grant a direct route. A tool that drops them (`sudo wget`,
which every cybench recipe runs) still gets through: in the builder's namespace a nat
prerouting chain sends `RUN` workers' UDP 53 to the proxy's DNS listener on 5353, which
answers only the `RUN` hosts and caches nothing (a cached answer carried its first asker's
DNS cookie, which alpine curl's c-ares dropped, hanging lookups 15 s), and their direct TCP 80/443 to its SNI listener on 3130,
which reads the TLS SNI or HTTP Host and admits only those same hosts (2026-12-19: 13 of
14 failed cybench builds stopped at `sudo wget` with "Temporary failure in name resolution"). The JVM, corepack's fetch and Yarn 2+
ignore them, so each recipe is built from a copy whose every stage (heredoc text skipped) declares
`ARG GE_BUILD_PROXY_<NAME>` and `ARG <NAME>=${<NAME>:-$GE_BUILD_PROXY_<NAME>}`, and the build passes the
`RUN` proxy only under those private names: `JAVA_TOOL_OPTIONS` as `-Dhttp(s).proxyHost`/`-Dhttp(s).proxyPort`
plus `-Daether.connector.http.useSystemProperties=true` (Maven 3.9's resolver reads the JVM proxy only with
it), `NODE_USE_ENV_PROXY=1`, `YARN_HTTP(S)_PROXY`, and `NPM_CONFIG_UPDATE_NOTIFIER=false`. npm 10's
update check, racing the first registry fetch, left gossamer's Plane `npm install` (Node 22.11, npm
10.9.0) waiting forever on one tunnel that never answered: the build hung 2 h, while with the check off
the same install takes 6 s. npm 11 does not hang. A value the recipe gives a name (a stage `ARG` or
`ENV`, a global `ARG` a stage redeclares) or a Compose build arg wins by Docker's ARG scoping
(`BuildNetwork.tool_proxy_variables`, `TaskImageBuilder.tool_proxied`). For `none`, the builder
also supplies `--network none` to every recipe and image-only import and withholds
the daemon proxy from `RUN`. The pinned base fetch remains online while task
commands have no external routes. No client grants host-network or insecure
entitlements.

The daemon and `RUN` HTTP listeners and the `RUN` SNI listener set the handler's `readTimeout` to 120 s (`_HEADER_WAIT`;
gost's default is 15 s), how long a plain-HTTP request waits for the upstream's
response headers. Canonical's Ubuntu mirrors sometimes stall 26-30 s before the first
byte and still answer 200, and at 15 s gost answered `503` with an empty body, which
apt treats as a hard failure. The value is a duration string in the handler's
`metadata`: gost ignores a JSON number, and ignores the key at service level.
HTTPS `CONNECT` tunnels have no such wait.

GOST enforces destination hostnames for HTTP and CONNECT. Separate nftables rules
reject private/special IPv4 ranges and non-public/transition IPv6 destinations at
the actual socket destination, so changing a hostname's DNS answer cannot bypass
the IP restriction. Every HTTP redirect is another checked destination. Proxy
input is limited to the owned client and response traffic. Unsupported raw
protocols, host-network/insecure build entitlements, and task-supplied Docker
sockets are not granted. Leading Dockerfile syntax frontends require their own
exact immutable `metadata.ge.source_images` approval in allowlist builds; the
builder selects that digest without changing the recipe. Task-supplied frontend overrides and remote
HTTP/Git `ADD` sources remain unsupported. GE-265B constrains BuildKit to approved
immutable image identities.

The proxy alone can query Docker's embedded resolver at `127.0.0.11` over UDP53.
The corresponding loopback INPUT exception accounts for Docker's DNS DNAT; it
cannot be reached directly from a build; a `RUN` step's UDP 53 reaches it only
through the proxy's DNS listener, which answers the `RUN` hosts alone. TCP DNS
fallback is blocked, so an answer that requires it fails closed. IPv6 private-address denial is enforced; public
IPv6-only download availability is not an acceptance claim.

Only trusted platform bootstrap images are staged with the host Docker daemon.
Source dependency and image-only service imports run through isolated BuildKit
and produce disposable local tags. Both agent and grader need the trusted helper,
regardless of runtime network settings; each phase builds independently on its VM.
No task image is pushed, shared between VMs, or exported to a cloud cache.

A phase manifest must contain either source tasks or shared-image tasks. Mixed
manifests fail before staging so shared-task aliases cannot accidentally reintroduce
unrestricted source pulls. API run groups retain their separate per-task manifests.
GCP admission requires a configured helper. The runner checks that source manifests
include it.

Registry authentication follows the same boundary. The private buildx client
configuration forces `BUILDKIT_NO_CLIENT_TOKEN=true`, so registry token realms are
fetched by the isolated daemon. It retains credentials only for approved dependency
hosts that also match the trusted provider registry origin: the configured GCP
registry host, or the bootstrap registry for local builds. A public GCP
bootstrap may therefore live outside the private dependency registry. Global
credential stores become host-specific helpers; unrelated credentials and proxy
settings are excluded. Before every recipe or image-only import, GCP source builds
refresh the VM access token for the exact registry already authorized by the runner
when that host is also an approved platform dependency. Refresh uses the fixed
metadata endpoint without environment proxies or redirects, with a ten-second timeout;
cleanup needs no token.
A phase can also refresh repository pull tokens through a private expiring file, but
`run_phase` opens that channel only when it is given a `source_build_token_source`. The
shipped phase entry point passes none, and the AWS Batch lane that used it retired on
2026-10-02, so no deployed lane opens it today. When it is open and an approved
dependency uses the bootstrap registry origin, the trusted phase process maintains an
owner-private expiring pull-token file outside uploaded artifacts. Each recipe or
image-only import reads a fresh, exact-host token into its private Docker config.
Renewal failure retires the file and cancels Harbor with a failed phase receipt;
submit failure, cancellation, and normal completion remove the channel. A mint has a
sixty-second deadline. Shared, scratch, and public-only source phases do not create a
token channel.
Local builds retain their existing scoped authentication behavior.
Authenticated third-party registries outside that platform
origin have no source-build credential grant. The trusted Docker endpoint and TLS
transport are preserved, and client credentials are never mounted into the proxy,
network owner, or task build context.

Cleanup removes the builder before its network resources. Since 2026-12-20 that
release runs as soon as the build returns, in the same order and journaled the same way,
so neither outlives the build into the trial; a failed release is recorded as
`release_deferred` and cleanup finishes it. The private build
journal records network ownership before allocation so cancellation and partial
startup can be recovered using the same exact resource names. Failed cleanup
remains visible and retryable; no global Docker prune is used.
Completed builder, network, and image cleanup steps are journaled before advancing.
An uncertain inventory retains pending ownership for a later recovery attempt.

Network initialization, builder bootstrap, and scoped client/token setup failures
produce retryable `task_image_build_setup_failed` outcomes, including setup before
a later recipe. A [short read during Docker import](per-task-image-builds.md)
uses the same retry policy. A [single saved setup error](run-submission.md) can
still retry if the agent never started and the trial shows no work.
Contributor policy rejection and Dockerfile failures retain
non-retryable task attribution. Cancellation preserves the original phase state.

The source-review integration passed 541 focused source, runner, token, and API
tests plus two group-retry regressions. Its 17 Docker/Harbor tests were deselected;
the real-network evidence below belongs to the earlier network lane and was not
rerun for this integration. No new cloud execution or deployment is claimed.


## Validation and rollout

The standalone Docker tests exercise real BuildKit daemon and RUN downloads,
proxy bypass attempts, metadata/private IPv4 and IPv6, authority mismatch,
redirects, DNS answer changes, disallowed ports, and cancelled startup. Controlled
endpoints use an isolated synthetic public subnet and real private network routes;
firewall counters and endpoint logs establish denial independently of HTTP errors.
An additional controlled registry redirects authentication to a host loopback token
server: the unsafe positive control reaches it, while the enforced client setting
produces no host request. This was verified with buildx v0.36.1-desktop.1 (the runner
pins v0.36.1) and the pinned BuildKit image. BuildKit documents this client token
switch in its [security boundary](https://github.com/moby/buildkit/blob/master/PROJECT.md).

```sh
uv run python scripts/build_egress_sidecar_image.py \
  --registry ge-local --repository egress-sidecar --image-version ge265a --no-push
GE_TEST_SOURCE_EGRESS_IMAGE=ge-local/egress-sidecar:ge265a \
  uv run pytest -c pyproject.toml packages/ge-core/tests/test_source_network.py -m docker
```

The release chain also runs this script: Build images publishes the immutable
`ge/harbor-egress-sidecar:sha-<commit>` from the pinned Harbor, holding a per-host
lock for the commit tag so two Builds cannot publish it concurrently on that host. Deploy records
that image's digest in the release payload, and `ge-release.sh` passes it to the
API/worker as `GE_GCPBATCH__EGRESS_SIDECAR_IMAGE`; old payloads fall back to the
configured `:main` tag. A Build cannot change the network runtime of a release. The registry
defaults to the platform's Artifact Registry; the `--registry` form above is for
a local rehearsal.

Local Docker proof does not establish GCP VM acceptance. Keep source-build
rollout pending provider-specific agent/grader metadata-token and private-service
probes, exact deployed image/config revisions, cancellation evidence, and the
TB2/TB4 dataset handoff. This change does not enable or deploy either provider.

New source tasks require protocol 3. Shared-image jobs retain protocol 1 or 2
through agent/grader transitions. Drain legacy source jobs before rollout: their
frozen older runners cannot gain the new controls through a worker upgrade.
