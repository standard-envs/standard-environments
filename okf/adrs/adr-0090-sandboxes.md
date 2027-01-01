---
type: adr
title: "ADR-0090: Sandboxes"
description: "Offer sandbox machines through an optional server capability and a shared configuration format."
resource: "packages/ge-cli-core/src/ge_cli_core/harness_package.py"
tags: [adr, sandboxes, configuration, hosting]
status: stable
timestamp: "2026-12-22"
sources:
  - "scripts/sandbox_bake_state.py"
  - "infra/control-plane/dev/sandbox_bake_job.tf"
  - "packages/ge-cli-core/src/ge_cli_core/harness_package.py"
  - "cli/src/ge_cli/_sandbox_files.py"
  - "cli/src/ge_cli/_sandbox_mcp.py"
  - "web/src/app/(app)/tasks/tasks-sections.ts"
related:
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/adrs/adr-0046-prepaid-launch-gate.md"
  - "okf/adrs/adr-0072-evaluations-sidebar-navigation.md"
  - "okf/adrs/adr-0079-live-agent-tracing.md"
  - "okf/adrs/adr-0083-combined-hosted-release.md"
  - "okf/adrs/adr-0109-sandbox-image-push-and-private-registries.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1152"
  - "https://linear.app/standard-environments/issue/STA-1846"
  - "https://linear.app/standard-environments/issue/STA-1822"
  - "https://linear.app/standard-environments/issue/STA-1905"
  - "https://linear.app/standard-environments/issue/STA-1908"
---

# ADR-0090: Sandboxes

Accepted on 2026-12-22 in [STA-1152](https://linear.app/standard-environments/issue/STA-1152). This records the target design; later tickets implement it.

## Context

A sandbox is a machine started for one piece of work from a repository's Dockerfile.
Servers may offer sandboxes without making them a requirement for every installation.

## Decision

### Optional capability

A server that does not offer sandboxes has no `/sandboxes` routes and shows no sidebar
entry for them. A host image is maintained by the service, and a customer's image is
baked once and reused at each launch. Each sandbox has a host disk made from the shared
host image and a Docker disk made from the setup's image.

### Configuration

Read `[sandbox]` in `se.toml` on its own, like `[harness]`, so it works beside `[tasks]`
and `[team]`. It holds secret names, never values. A launch may override size, expiry,
prompt, repository, branch, secrets, MCP servers, network and `privileged`. `stop_after`
defaults to one hour when nothing names it.

Launch, Triggers and Schedules offer Open (`open`), Listed hosts (`list`) and Off
(`off`). Launch defaults to Open without a setup. With a setup, Use setup default
inherits the mode from its revision. An explicit choice overrides the mode even
when it matches the default. Triggers and schedules use the current setup revision
when they run; Command triggers omit the network override picker and inherit the
setup revision's network. Each launch pins that revision and its hosts regardless of
the mode override. Later setup edits affect future launches. Carry-in and Tailscale
require Open.

An optional `registry_secret` names a build-only private registry credential used when
pulling `FROM` images during builds and is omitted from dumps when unset; see
[ADR-0109](adr-0109-sandbox-image-push-and-private-registries.md) for the target push
and private registry pull design.

`privileged` is true when nothing names it. The container then starts with Docker's
`--privileged`, so root in the container can use the whole machine. With `false` it has
Docker's normal limits. The choice is fixed for the life of the sandbox. No wall between
customers rests on it, because each sandbox has its own machine.

Each size sets a minimum disk: 20 GB for `micro`, 30 GB for `small`, 40 GB for
`medium`, 50 GB for `large` and 100 GB for `xl`. `disk_gb` can raise that floor, never
lower it.

```toml
[sandbox]
name = "my-team"
dockerfile = "path/to/Dockerfile"
size = "large"                # micro | small | medium | large | xl
disk_gb = 50
stop_after = "24h"            # default "1h"
repo = "owner/name"           # optional: the repository the sandbox clones
branch = "main"               # optional
on_timeout = "stop"           # stop | delete
privileged = true             # default true | false: Docker's normal limits

[sandbox.start]
command = "start {name} {repo} {prompt}"  # the prompt is passed only when the command names it
prompt = "/start {prompt}"

[sandbox.finish]
when = "signal"               # signal (default): se-done, or the expiry | exit: the start command ended | time: only the expiry
command = ""                  # runs inside before files are saved
save = ["run.json", "logs/"]

[sandbox.access]
secrets = ["GITHUB", "DEEPSEEK_API_KEY"]
mcp = ["linear"]
tailnet = "home"
network = "open"              # open | list | off
hosts = []                    # used when network = "list"
```

A Command trigger launch is an explicit exception to normal setup prompt opt-in: it
overrides `[sandbox.start]` with the trigger's saved `command` (preserving the saved
lane name in `{name}` and `SE_NAME` even when a physical sandbox name collision adds a
numbered suffix such as `-2`), composes the first message literally from optional
`starting_command` and the press text (the saved prompt, or an explicit one-run edit,
with any extra text for that run joined by one space) without event placeholders or `event-data`
tags, and sets `SE_PROMPT` explicitly even when `command` omits `{prompt}`. Normal
setup prompt opt-in and `[sandbox.finish]` behavior remain unchanged.

### Lifecycle and access

Match Docker's sandbox behavior where there is a choice, so an existing workflow can
move across with familiar behavior. At its time limit, a person's sandbox is stopped
and kept by default; an event trigger's or schedule's sandbox is saved and deleted by
default, as is a sandbox whose `finish.when` is `"time"`. A Command trigger launch is
an explicit exception: because a person starts it with Play, the service sets
`on_timeout = "stop"` explicitly, overriding both the setup's `on_timeout` and the
unattended trigger default (while early completion under `finish.when` still saves and
deletes).
The configuration, API and `create --on-timeout` can choose the timeout action.

### Connected repository access

A personal launch may opt in to a personal repository connection as its GitHub
access. It sends `github_app: {"source_id": "<UUID>", "scope": "read" | "write"}`
to `POST /sandboxes`; `scope` defaults to `read`. The repository must be one the
caller connected in Settings -> Repositories, and `repo` must match its `owner/name`
ignoring case. The option is for personal launches only: shared organization
workspaces, shared setups, triggers and schedules cannot use it, and it cannot be
combined with the `GITHUB`, `GH_TOKEN` or `GITHUB_TOKEN` secrets. Read asks for
contents and metadata read access; write adds pull-request write access; neither asks
for `workflows: write`. The service checks the connection and the caller's current
GitHub permission, mints a fresh installation token for each request, and requests its
revocation when the request ends, including on errors and disconnects.

`se sandbox create` and `se sandbox run` accept `--github-app-source UUID` and
`--github-app-scope read|write`; the scope defaults to `read` and is refused without a
source. Without these options the launch uses saved keys as before.

`stop` keeps the sandbox; `rm` and Delete end it. The lifecycle distinguishes
`stopping`, `stopped` and `ended`. The TTL clock stands still while stopped: a stopped
sandbox's `expires_at` is not cleared but set to the day the sandbox is kept to, and a
successful start sets a fresh running interval, subject to the available balance. A
person's SSH or command connection starts a stopped sandbox; service connections,
browser terminals and ports do not. Opened ports are accessible to signed-in people
only, rather than publicly, to restrict access.

A program in a running sandbox can report a named port to its local relay, which
passes it to the service for display in Ports; reporting the same name replaces its port.

Deleting a stopped sandbox with its files saved applies the same enrollment and
prepaid credit checks as starting it; refusal returns HTTP 402. An internal payer is
exempt from enrollment. Deleting without saving skips those checks
and does not start the stopped sandbox. An accepted delete of a stopped sandbox
whose account is suspended discards its files. At its 59-day expiry, an unenrolled,
unfunded or suspended sandbox is deleted without starting or saving its files.
When an enrolled organization's prepaid credit runs out while it pays for a
stopped sandbox and it has no authorized saved payment method, the date the
sandbox is kept until moves to 24 hours after the shortfall is first seen, or
stays at day 59 if that is sooner. Credit that covers the usage already accrued
and leaves a positive balance, an authorized saved payment method, or a payment
exemption restores the 59-day date. If the shortfall lasts until the shortened
date, the sandbox is deleted without starting or saving its files, and its
storage usage continues until then.

Listing or downloading saved files requires current sandbox access; a suspended caller
or sandbox workspace gets HTTP 403. Listing does not check credit. Each download uses
the general download admission in [ADR-0046](adr-0046-prepaid-launch-gate.md), rather
than the sandbox compute enrollment check: an enrolled prepaid payer without available
credit gets HTTP 402. The response meters transmitted bytes as download transfer usage
under the organization returned by admission. The CLI exits 2 on a suspension refusal
and 3 on a download credit refusal.

Whatever `network` says, a sandbox cannot send on TCP port 25: the sandbox network denies
it on every machine, because a sandbox machine and a container on it both reached a mail
server on that port when measured on 2026-12-23. That rule leaves ports 465 and 587 alone.

If saving has not succeeded when its retention deadline arrives, the machine is
stopped and kept for recovery; if stopping itself fails, it is deleted. Keeping it
allows a person to reconnect and retry the save.

### CLI

`se sandbox` uses the names and meanings of Docker's `sbx` commands so existing
workflows remain familiar. These include `create`, `run`, `ls`, `inspect`, `exec`,
`ttl`, `stop`, `attach`, `rm` and `setup ssh`, as well as commands for secrets,
ports, schedules, MCP, templates and copying files. The MCP commands are
`se sandbox mcp ls [SANDBOX]`, `se sandbox mcp auth SERVER`,
`se sandbox mcp auth status [SERVER]` and `se sandbox mcp auth rm SERVER`; server
names come from the server's registry, never a hardcoded list. `check`, `build`, `files`, `ssh`, `cp`
and `resume` are also available; `check` is local and needs no server. `ttl` shows time
left or adds time without shortening it. `stop` and `resume` are in the CLI (STA-1186)
and work once the server has their routes. `attach` opens a sandbox's shell, starting a
stopped or resuming one first, and `run NAME` starts a stopped or resuming sandbox
that already exists (and a stopping one of the caller's). Commands that need a server
print "This server does not run sandboxes." when the server has no `/sandboxes` route.

### SSH

`se sandbox setup ssh` writes `ssh/config` in the `se` configuration folder and puts one
`Include` of it at the top of `~/.ssh/config`, so `ssh` and SSH apps reach
`NAME.sandbox`. Run `se sandbox setup ssh` once and copy files both ways using `scp`,
`scp -O`, `sftp` or `rsync`. Relative paths start in the sandbox's work folder
(`/run/se/workdir`, `/workspace/<repo>` for a repository sandbox or `/workspace`
otherwise), or in the container's own folder without warning if that work folder has
been removed. The host image builds static amd64 `sftp-server`, `scp` (from OpenSSH
10.6p2) and `rsync` (3.5.2) with musl and mounts them read-only at `/opt/se/bin`, so
transfers work in a minimal customer image with none of those tools; `PATH` appends
`/opt/se/bin`, so a customer image's own `scp` or `rsync` wins. File transfers report
`ssh-signed-in` the same way as a shell or command. `se sandbox cp` runs the person's
`scp` with `-s` (SFTP) and this config, so it needs OpenSSH 8.7 or newer. The `Include`
goes at the top because `ssh` takes the first value it reads.
The rest of the person's file, its permissions and a symlink to it are kept. That
configuration checks the host key strictly, turns agent and X11 forwarding off, and
connects through `se sandbox ssh-connect`. `se sandbox ssh NAME [-- command]` runs the
system `ssh` with that configuration alone, so it works before setup. When several
sandboxes carry the name, it prints their ids and connects to none. Connections were
tested from OpenSSH 8.4 on; 8.1 is too old.

A git link in someone else's repository can choose the host and the login name, and `ssh`
runs our command in the person's shell. So the configuration applies only to the login
name `sandbox`, the only one a sandbox accepts, and to hosts without a single quote, and
the command holds no login name. One case stays open: in tcsh, with an OpenSSH before 9.6
that lacks the backported check, a line break in the host can still run a command.

Each SSH connection uses a short-lived certificate signed through Cloud KMS for one
sandbox and a one-use ticket for the gateway. The gateway redeems the ticket before
opening the connection. The service checks the person's current access both when it
issues the ticket and when the gateway redeems it. A certificate alone cannot open a new
connection through the gateway.

On the person's computer, `se sandbox ssh-connect` keeps one background `ssh-agent` per
sandbox host name and loads each ephemeral key for four minutes (`-t 240`). It stops the
agent at the next connection to the same server after its sandbox is no longer listed.
When the socket path in the configuration folder exceeds the OS Unix socket limit, the
socket lives in a per-user `se-ssh-*` folder under `XDG_RUNTIME_DIR` or `/tmp`. An agent
whose process number was never recorded may stay running without keys rather than being
searched for by process list. If two logins share one `ssh` folder at the same moment,
one setup may fail and the next try succeeds.

### Web proxy

The gateway runs two host-network containers from one image. Core (UID 65532)
reads the CA secret. The web proxy (UID 65533, TCP 8444) gets the signing key
in memory through core's bearer-authenticated listener on `127.0.0.1:8082`.
A compromise of either process can still expose the signing key that sandboxes trust.

For Listed hosts, the proxy checks the pinned setup revision's allowed hosts.
Off ignores the list. Both modes allow HTTPS exceptions for Git reads of the
launch repository and valid PUT requests to the sandbox's output prefix while
saving. Authorized MCP tools use the gateway separately. A sandbox request to a URL
returned by a tool still follows the sandbox's network policy. Credential hosts
limit where the gateway can substitute a stand-in key and do not grant network access.

The startup script [checks the firewall rules](../../infra/sandboxes/README.md#proxy-certificate-authority)
before enabling the gateway services. The host nftables table
`inet se_gateway_proxy_egress` restricts UID 65533.
It permits established TCP traffic from port 8444 in the reply direction of
connections originally addressed to port 8444. It also permits TCP to the control
listener and UDP or TCP port 53 to `169.254.169.254` and `fd20:ce::254`.
It then rejects link-local, loopback, host-local, RFC 1918, shared IPv4
(`100.64.0.0/10`) and unique local IPv6 destinations.

### Outage fallback

On 2026-12-29 sandboxes lost web access when the site stopped answering for
6 minutes 18 seconds. Gateway core asks the site before reusing an answer
for `/web/connect` or `/web/swap`. If the call fails or returns a 5xx, core
can reuse an approval or key substitution for the same sandbox and request.
The site's own 502 for an unreadable key counts as an answer.

A refusal immediately clears the saved answer for that request. A 401, the
unreadable-key 502 or a detected key change clears the sandbox's previous
answers immediately. Core excludes one-use GitHub App tokens.
MCP tools still need the site for a separate access check.

The 10-minute window starts when core sends the original request. Reuse
doesn't extend it. Core checks age on reads and writes without a timer.
Restarting core clears the saved answers.

On 2026-12-29 the principal approved two exceptions to the Code rules in
`CLAUDE.md` ([STA-1908](https://linear.app/standard-environments/issue/STA-1908)).
The exception to Code rule 13 lets core keep these answers in memory across
requests. The exception to Code rule 12 caps the cache at 2 MB per sandbox
and 64 MB total. Core evicts the oldest entry first within a sandbox. At
the total limit, it starts with the least recently updated sandbox.

### Sidebar

A server may add deployment sections (and optional nested `children` links) in the
persistent left sidebar ([ADR-0132](adr-0132-persistent-left-navigation.md), superseding
[ADR-0072](adr-0072-evaluations-sidebar-navigation.md)). With no additional sections,
the sidebar shows only the core Workspace and Explore groups.

### Charge so far

A sandbox page may show its posted compute charges plus an estimate for the charge
in progress, calculated from the row it already holds. The Sandboxes list table may
show the same charge so far plus the recorded customer-paid outbound data charge in
its Total cost column, and the time to expiry, or the time it is kept while stopped,
in its Time left column, calculated from the same row. One-shot minute timers may
refresh those figures after one minute and be set again while the sandbox has not
ended, including while a charge runs or the sandbox is stopped. They stop once the
sandbox or the list's last row has ended and read no server state. The charges page
retains its existing refresh behavior. [ADR-0020](adr-0020-accounts-see-charges-not-cost.md)
defines the sandbox information sent to an authorized viewer.

### Paid time and the balance

For an organization that pays from a prepaid balance, a sandbox's expiry stays inside what the balance covers. A launch
and `ttl` count the charges running now and the time already promised to the organization's other running sandboxes, and
are refused past that. The sum is made while the organization's balance row is locked, so two requests cannot both spend
the same credit.

[ADR-0046](adr-0046-prepaid-launch-gate.md) takes neither step for evaluations. A sandbox differs: it is one machine
with a known hourly price and a chosen expiry, so what it may spend is known when it starts. The hold covers sandboxes
only: other work can still spend the balance first, and accepted work may still take it below zero.

### Outbound alarm

Google measures what each sandbox VM sends, outside the VM, and one alert policy in the sandbox
project emails a person when a VM passes a level within 24 hours. It only alerts: a person decides
what to suspend. The level is a deployment secret, so the repository does not tell a sender how
much goes unnoticed. [`infra/sandboxes`](../../infra/sandboxes/README.md) declares it.

### Runs

In [STA-1769](https://linear.app/standard-environments/issue/STA-1769/control-pane-pick-up-here-12282029),
the hosted API, gateway and page route [live workflow](adr-0079-live-agent-tracing.md)
traces without creating an empty run at launch. A first batch creating a run links it to
the sandbox when the web origin is valid; a batch joining an existing run leaves its link
unchanged. The sent lane, run and seat follow normal upload rules, and different lane or
run names make separate runs. The requested workflow is used when live and owned by the
launcher; otherwise the live setup workflow is used. If neither is available, the server
refuses the trace. Sandboxes without a setup do not trace.

The guest reads the project's `.se/workflow.json` and supports `SE_WORKFLOW_ID`,
`SE_WORKFLOW_LANE`, `SE_WORKFLOW_RUN` and `SE_WORKFLOW_SEAT` under normal tracing rules.
The guest relay and initialization changes are implemented, but forwarding a requested
workflow ID requires a host image containing the updated relay.

### Build log

A sandbox image build's log leaves its VM on the serial console and reaches the app over Pub/Sub
([STA-1189](https://linear.app/standard-environments/issue/STA-1189)). The builder marks each line of
build output with `se-build:`, and a log sink in the sandbox project passes on only the marked lines
of builder VMs: other console lines name the zone and project, and must not reach a browser.

### Release placement

[ADR-0083](adr-0083-combined-hosted-release.md) places infrastructure and deployments
in the public repository and hosted implementation in the private repository. The target
public release builds, migrates and deploys the two repositories together. Each repository owns
an Alembic migration chain with one tip; dependencies can change the effective heads.
The gateway has its own small image and is deployed by the public release after the main
application. The release workflow assembles the publication from both repositories,
migrates before deployment and replaces the gateway when its image or startup inputs
change. The [rollout procedure](../runbooks/main-vm.md#sandbox-gateway-rollouts)
describes template selection and image reuse.

Clean paired control-plane builds stage available sandbox bake controller scripts from
the selected hosted revision under `/app/scripts/`; dirty builds use the hosted working
tree. The private guest recipe is not staged in the application image. The public-only
image remains usable without a hosted checkout.

Shared host image bakes run in the `ge-sandbox-base-bake` Cloud Run job in the
control-plane project under the dedicated `ge-dev-sandbox-baker` service account,
instead of on a second Beast runner
([STA-1845](https://linear.app/standard-environments/issue/STA-1845)).
`infra/control-plane/dev/sandbox_bake_job.tf` declares the job, its baker
account, exact-object release-bucket access (`sandbox-base/input` read-only and
`sandbox-base/state.json` create/read/delete) and job-scoped deployer dispatch
grants (`run.executions.get`, `run.jobs.get`, `run.jobs.run`, `run.jobs.update`
and `roles/iam.serviceAccountUser` on the baker). `infra/sandboxes` grants the
baker [scoped bake resource access and the `se-sandbox-host-bake-events` subscription](../../infra/sandboxes/README.md#shared-host-image-bake).
The release deployer holds no direct bake grant there.

Deploy keeps its queue, dispatch, release order, rollback and input cache in
`sandbox-base/deployer.json`, which the baker cannot write. The shared
`sandbox-base/state.json` carries the controller request, owner, cleanup and result.
To confirm a submitting or submitted dispatch that has not been rolled back, Deploy
matches the result's dispatch ID, execution name and action (`promoted` or `noop`).
Cloud Run must report that ID as its sole argument, a completion time, a successful
Completed condition or a positive success count, and zero failed and cancelled tasks.
Deploy accepts the pinned image reference or the sole `linux/amd64` image manifest
in the same repository whose parent index bytes hash to the dispatch pin.
Deploy copies the confirmed inputs from its own dispatch record.

## Alternatives considered

- Put the fields in `[harness]` or `[tasks]`: this mixes running a machine with grading a task.
- Use a separate `sandbox.toml`: this adds another file to find.
- Ask for a settings flag before using the server: the missing route already says whether
  the capability is present.
