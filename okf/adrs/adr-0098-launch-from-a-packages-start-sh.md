---
type: adr
title: "ADR-0098: Launch a team package from its own start.sh"
description: "The person who added a package version may run its start.sh on the run's own Batch machine in place of our Harbor."
resource: "packages/ge-core/src/ge_core/gcp_batch/start_sh.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-27"
sources:
  - "packages/ge-core/src/ge_core/gcp_batch/start_sh.py"
  - "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "packages/ge-core/src/ge_core/models/start_env.py"
  - "packages/ge-core/tests/test_gcp_batch_start_sh.py"
  - "packages/ge-cli-core/src/ge_cli_core/repo_manifest.py"
  - "services/api/src/ge_api/routers/team_plans.py"
  - "services/api/src/ge_api/services/owner_trust.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/src/ge_api/services/start_env.py"
  - "services/api/src/ge_api/services/team_submission.py"
  - "services/api/tests/test_start_sh_grading.py"
  - "services/api/tests/test_start_sh_launch.py"
  - "services/api/tests/test_start_sh_picks.py"
  - "web/src/components/team-lineup.tsx"
related:
  - "okf/adrs/adr-0036-gcp-batch-job-write-isolation.md"
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/security-threat-model.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1766"
  - "https://linear.app/standard-environments/issue/STA-1736"
  - "https://linear.app/standard-environments/issue/STA-1565"
  - "https://linear.app/standard-environments/issue/STA-1585"
  - "https://linear.app/standard-environments/issue/STA-1597"
---

# ADR-0098: Launch a team package from its own start.sh

A `kind = "team-package"` task ([ADR-0073](adr-0073-committed-team-packages.md))
comes with a `start.sh` that builds its images, starts its services and runs
Harbor with its own agent class. A hosted run started our Harbor on the task
instead ([ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md)), so it
did not behave as it does on its author's machine. On 2026-12-24 the principal
asked for the option to launch from `start.sh`, for
[STA-1565](https://linear.app/standard-environments/issue/STA-1565) and
[STA-1585](https://linear.app/standard-environments/issue/STA-1585).

## Decision

`POST /jobs` takes `start_sh: {"args": [...], "env": {...}}`. The job config keeps it
under the same key. Without the key nothing changes.

For [STA-1736](https://linear.app/standard-environments/issue/STA-1736), the
task and benchmark forms share package discovery through `POST /tasks/team-plans`.
Each team plan reports whether the stored manifest lists a file at
`team/launcher/start.sh`. The task version determines this independently of
the roster. The existing contributor check still governs script execution.

### The task names its launcher (2026-12-28, STA-1736)

A version says who starts its agents, and every launch follows it:

```toml
[metadata.ge]
launcher = "package"
```

| Value | Who starts the agents |
|---|---|
| `agent` | Harbor starts the one agent picked at launch. |
| `team` | We start each member of the roster. |
| `package` | The version's own `start.sh` does. |

Without the key, or with another value, a team that holds a `start.sh` is `package`, a team
that holds none is `team`, and any other task is `agent` (`task_launcher`,
`ge_cli_core/repo_manifest.py`). The key is in `task.toml` because that file is stored with
each version. `se.toml` only says how a repository is imported.

The API decides, so no page, client or saved request can pick the wrong launcher.
`POST /jobs` and `POST /run-groups` turn a request for the version's own team into its
`start_sh` run, with its picks and default arguments (`services/task_launcher.py`). A request
that already names `start_sh` is unchanged, whatever the key says. Run again and Retry repeat
the launch they were given. Campaigns and comparisons take no team. A group that mixes `package` tasks with others is
refused, naming the tasks to launch apart. The pages have no option to switch and no form of
their own for a `package` ([one launcher](#one-launcher-2026-12-28-sta-1766)). They read
`GET /tasks/{id}/start-env`, which answers only for `package`, to know what its launcher can
take. With several versions selected they read it only for those tagged `team-harness`, or
`start-sh`, which indexing gives a `package` version with no team (`bundles.py`). The contributor rule stands, and anyone else gets its reason. `se task team-run` follows the
same rule.

### One launcher (2026-12-28, STA-1766)

A package had a form, a button and a run group of its own beside the ordinary launcher, so the
two drifted apart in options, buttons and logins, and ten packages took ten forms. The pages now
have one run form for every task. A version whose `task.toml` names a team fills the form's
Agent section with its seats, and everything else is the form a single agent has.

- The page sends a team launch and never names a launcher. The API reads that from `task.toml`.
- One lineup, held by seat name, serves every selected team. One task can be given its own.
- A seat opens beside the list on the same card a single agent has, filled with what it runs. Only what the
  person changes is sent. The card offers every login the launch admits for that harness (ADR-0082).
- Ordinary and team tasks launch together. The page splits them into the run groups the API takes
  and shares one concurrency cap between them.
- What only a package needs sits in the ordinary sections: its open names, its lanes
  (`supports_start_sh` on the lane row) and a judge its grader can call.
- Exact arguments, a name added by hand, run details and the TOML download left the pages. The
  API and `se` keep the first two, and `se task team-plan` shows a lineup.

[Primary UI Lab Consoles](../architectures/ui-lab-consoles.md) describes the parts.

### The site fills what it already knows (2026-12-28, STA-1736)

A package's `.env.example` is written for its author's own machine, so listing every line of it
asked again for logins and models the pickers above had just taken. The form now asks only for a
name that has a live line and that nothing else fills.

- **The team's proxy.** A package with live lines for `LANE_PROXY` and `LANE_PROXY_KEY` gets the
  proxy the launch picked for an agent, else one saved in the launcher's vault, a default before
  the newest (`team_proxy_env`, `services/start_env.py`). It happens in `resolve_start_sh_launch`, so the pages,
  `se task team-run`, groups and the API all get it. A launch that gives either name keeps what
  it gave.
- **Only a proxy on a private network is used unpicked.** Its pass is signed for that run and ends
  with it (`proxy_key`). A public proxy goes out as its own key, so it is used only when the
  launch gave it to an agent.
- **No name that starts with `LANE_PROXY` has a row.** The proxy is already in the vault.
- **Commented names** have no row. The API still takes one.
- **Not covered.** The two Rex evals need a proxy for Open Code Review even when every agent has a
  key of its own, so a person with no saved proxy cannot run them yet.

After contributor and sandbox admission, `resolve_start_sh_launch` resolves any
named lineup picks and the final grading placement before the job is written.

### Benchmark run groups (STA-1736)

`POST /run-groups` accepts `run.start_sh` keyed by the immutable task IDs in
the selection. Each value uses the individual package request. The server
checks the entire selection with the original contributor rule and the Batch
sandbox before creating jobs. Package groups require a common execution plan
and grading placement. The group shares the existing image admission ledger
across its tasks, including image checks made before falling back to package
grading. A shared lineup must fit each task. To change the lineup,
send one set of picks in `team_lineup.seats`.
Omitting it leaves each package's own roster in place, including groups of
different authored shapes. Campaigns and harness-version comparisons keep
their current launch contract.

Each task and round has one job. The group retains the request for Run again.
Each initial job carries its resolved invocation, and the comparison digest
includes each version's package execution digest. The latter includes the
effective ordered arguments, roster changes, saved binding references and
grading placement. Login values are resolved for the worker's payload, outside
group records and comparison identity. When the package grades in place, its
group fingerprint skips dataset image identities. Groups with platform grading
still include resolved dataset image identities. A request that omits
`run.start_sh` keeps the ordinary group identity and dispatch.

Package groups keep the versions they selected. To run a newer version, submit
a new package launch for that version.

The group target's judge field describes one representative initial job.
Other package jobs can name different in-place judges.

An agent retry in either route checks the original submitter, task contributor
and Batch lane. A gateway seat gets a fresh job-scoped route from its retained
binding. A grade-only retry uses retained outputs.

The Batch agent phase restores the package's own layout and runs `start.sh` in a
container of the runner image, with the machine's Docker socket. The phase runner
starts that container where it would start Harbor, so Stop, the time limit, the
exit code and shipping stay as they are. The package's `jobs` folder
is the phase's job folder. Everything else in the package stays on the machine and
is deleted when the launcher ends.

Omitted or empty `args` with `literal_args` unset or `false` (including legacy
saved empty `args: []` rows) become `--yes --job-name <job id>`. Nonempty `args`,
or an empty list `[]` with `literal_args: true`, are passed word for word without
adding Harbor flags. A launcher that names its own job folder has that folder
renamed to the job id after it ends, when it is the only one. Until then the live
steps are read from it under its own name.

### Who grades (2026-12-25, STA-1597)

`start.sh` runs the agents, and our own grader phase grades what they left, as in any
two-phase run. The principal asked for this in
[STA-1597](https://linear.app/standard-environments/issue/STA-1597), so that a run is
graded and regraded by one step, with the judge picked on the site. The default arguments
then end in `--disable-verification`, Harbor's own option, and the grader's config has no
`start_sh`.

The launcher still grades its own run, in place, when our grader could not do it or would
grade without something the script was given:

- the task has `[[steps]]` or a shared verifier, which Harbor cannot regrade;
- an ordinary launch of the task would be refused, for its images or its Compose file;
- the request sends nonempty `args`, or sets `literal_args: true` (including with
  `args: []`), since those go to the script word for word;
- `start_sh.env` holds a judge name, a `JUDGE_ENV_*` name or a name `[verifier.env]`
  reads. A name the request's own `env` and `judge_credential_id` give our grader does
  not count;
- `[verifier.env]` requires a name that an ordinary run of this request would leave
  unfilled, such as `REWARDKIT_JUDGE` when no judge is picked. Our grader would stop on
  it after the agents were paid for, and the script may have a value of its own.

None of these refuses the launch. The judge comes in the request's ordinary `env` and
`judge_credential_id`. The script gets its names in `.env` either way, and its login only
when the script grades.

`env` fills the package's `.env` (STA-1585). Each name takes a plain value, or the id of
one of the submitter's saved credentials and which part of it, its key or a proxy's
address. The names come from the package's own `.env.example`, never from a list in our
code. A plain value is stored with the run and anyone who can open the run can read it.
A login is resolved by the worker for the person who submitted, travels in the run's
secret payload beside the task's own secrets, and is written to `.env` at mode 0600 on
the machine. No table was added and no typed secret is accepted: a secret comes only
from a saved credential. What the launcher prints is masked by the exact text of the
submitter's saved secrets, as saved and as `.env` holds them.

The launcher picks each seat's model, and one team can use models of several providers.
So a private proxy's key for such a run opens any model of that one saved proxy while the
run is running. That is no more than the same person's public proxy login gives a
launcher, which gets the proxy's own key.
[ADR-0040](adr-0040-cli-api-proxy.md#the-key-of-a-startsh-run-and-geminis-own-path-2026-12-24-sta-1585)
says what the platform checks on each call.

The person picks this run's agents and judge in the ordinary run form, as for any
run. Submit takes `team_lineup` beside `start_sh` and turns each agent's pick into
what a launcher already reads. The [ordinary team API's named override](adr-0063-team-evaluations.md#implementation-boundary)
is outside this contract. A request with both `start_sh` and `seats.<name>.override`
is refused. A harness, model or effort becomes that agent's changed
fields in the job config's `start_sh.members`. An agent keeps the package's command only when
the pick is the harness that its CLI and model mean, and a harness that shares its program's
name with another is written by its own name. So Cursor picked for a Grok agent that the
package calls `cursor-agent` arrives as `cursor-cli`, with no command. A native login or
CLI proxy becomes entries of `start_sh.env`. The machine sets the fields in the run's
own copy of `task/task.toml` before `start.sh` starts. With no `members` it does not open
that file, and the stored version never changes. An agent nobody changed keeps the
package's CLI, model, effort and login.
An effort fallback keeps the explicit model, credential route and other options.

For a saved API key on the [BYOK route](adr-0082-team-credentials.md), the owner can
pick a compatible harness when the package declares all three `TEAM_SEAT_*` names for
that seat, those names are distinct, and Batch has a reachable HTTPS inference origin.
The job freezes the named binding under `start_sh.gateway_seats` and stores a gateway
route per selected role. Retry freezes fresh routes from that binding. A credential-only
pick writes a model change when the gateway's served ID requires one. The package's own
command must be able to send that ID. A retained command's grant records an effort
when that command passes the bound level with the served model. The agent gets its
scoped key through its private `.env`. For separate grading, the worker holds a grader
payload without the gateway seat material and retires the full agent secret before launching the grader with its
own pinned secret version. Drain these separated launches before rolling back to a
worker that predates this handoff.
This route delivers the named environment tuple to the existing package reader and
applies the model to `task/task.toml`. A package that keeps a second roster file reads the
picks from `task/task.toml` itself.

When `GET /tasks/{id}/start-env` reports `site_grades: true` (from `resolve_sandbox` with
`image_publisher=None` and `_verifier_rules` on `task.toml`, failing closed on transient
errors), `task.toml` has a separate verifier and no `[[steps]]` (`siteCanGrade`), no filled `.env` name outside the picked judge's supplied names matches
`verifier_in_place_names` or starts with `judge_env_prefix`, and any complete picked judge
satisfies `verifier_required_names`, the page uses the ordinary judge picker and sends the
judge in `env` and `judge_credential_id`, for a package with no team too. When
`verifier_required_names` is non-empty (such as `REWARDKIT_JUDGE`), the picker stays usable to
choose an ordinary judge (including a file sign-in or gateway-only judge), and the unset judge
option reads **Task default** (`startShUnsetTaskDefault`) because leaving it unset falls back
to running the package's script for grading (`start_sh_grading`, without assuming the script
provides a default judge); picking a judge switches to site grading, fills in the
default login, and holds Start while the picked judge has none, and clearing restores the unset
**Task default** state without sending hidden judge or login entries. Self-hosted judges are
left out, as they take no login. Otherwise the script grades: the page offers what a script can
take, asks for no login, and writes the judge to `start_sh.env`. Clearing a verifier `.env` input restores the ordinary
picker without sending hidden judge names. If a
direct API launch or an admission change between page load and submit still makes the launcher
grade, the API writes the picked login into `.env`. A sign-in that is a file does not fit
there, nor does a Codex judge's API proxy, whose address needs `/v1` added. A judge only our
gateway serves cannot be reached from there. None of these three judges can run then.

Any other CLI proxy is offered to the judge even when the verifier's allowlist does not name it. The run adds the
picked proxy's host to the verifier's own allowlists in its private `task.toml` (`with_verifier_host`), as an ordinary
run gives Harbor `extra_allowed_hosts`, and the page offers it only where Harbor's reading of that copy lets the host
through. A graded step's own allowlist takes the host too. A verifier with no network, or one that shares the
agents' network, is not opened, and a proxy whose hostname Harbor refuses is not offered.

Such a job has no `job_team_seats` rows, since only the changed agents are in its config. When
its results are stored, `_job_roster` (`services/results.py`, STA-1591) takes the plan from the roster in the stored version's
`task.toml` with `start_sh.members` laid on top, so each agent's role, harness, model and effort
are stored as they started. A grading takes the plan of the run it grades. A job that names no one
stored version, or whose version cannot be read, gets no plan and shows none. Ingest can retain a
[lineup digest](adr-0063-team-evaluations.md) even when unknown credentials leave the run unranked.

What the launcher leaves behind is what any team run leaves: the same files, in the same
places, read by the same code (`team_evidence.py`). Only the writer differs, since the
launcher starts the agents. The Import from GitHub guide lists them, with what the page
shows when an optional one is missing. Nothing is refused for a missing one.

The names a login is written under are the same for every package. The Import from GitHub
guide lists them for package authors. A launcher that does not read a name ignores that pick.

### Comparing package teams

The worker records agent funding from the saved key bindings the launcher receives and
its agent gateway routes. A saved subscription takes precedence over a user's API key
or proxy, then platform funding. Judge bindings and address-only picks do not establish
funding. A missing agent credential leaves the source unknown when its kind was not
frozen by a route. Ingest and backfill read the saved bindings even for jobs whose
gateway handoff already recorded an API-key tier.

Scoring verifies the package launch on the stored agent job, including when a regrade
uses an earlier run. It uses the run's retained seats when the job has no frozen seats.
The configuration includes `launcher: "package"` and the package's custom class
references, so a platform team with the same lineup has a different configuration.
The custom environment's effective `delete` and `keep_containers` settings also
distinguish package configurations.
The verifier and judge checks still apply. Scoring checks the original package launch
for a key bound under a judge name or a raw key shared with the effective judge.
This also applies to regrades. An address-only binding or a matching credential ID
for a scoped proxy grant does not by itself show the launcher received the judge's key.

## Who may launch

A launcher with the Docker socket controls its machine, and that machine holds
the shared runner identity (TM-27 in the
[threat model](../architectures/security-threat-model.md)). So only the person who
added the exact version may launch it, and only when every unreviewed,
non-benchmark ancestor in its fork lineage is owned by that same person
(`contributor_authored_lineage`, `start_sh_refusal_for_subject`, and batched
`start_sh_refusals_for_subjects` in
`services/api/src/ge_api/services/owner_trust.py`; missing or cyclic ancestors
fail closed; an admin gets no exception). `POST /jobs`, package run-group
admission (`run_groups.require_package_selection`), and package retries
(`jobs.start_sh_retry_refusal` from `retry_agent_job` and
`run_group_retries._create_run_group_attempt_replacement`) refuse on violation,
`GET /tasks/{task_id}/start-env` (`start_env.read_start_env`)
answers 404, and the worker repeats the check via `start_sh_refusal_for_job`
before `_require_job_compose` and `_task_secrets` (failing unstarted with
`failure_reason="environment_configuration"`). A retry is open to the job's
submitter alone, who is that person.

## Consequences

- It runs on the `gcpbatch` lane only. The local Docker lane has no machine to
  give the launcher.
- No image or Compose file refuses the launch, since the launcher builds and pulls its
  own. Submit asks what an ordinary launch would, and freezes the images for our grader.
- When our grader grades, the picked judge's login is not on the launcher's machine, since
  the script can read all that machine can. It waits in `ge-job-<uuid>-grader` with only the
  worker as reader (never granted to the runner account). Once the agent phase's Batch job has
  succeeded (`done.json` written, so the agent phase cannot resume), `_advance_to_grader`
  promotes that payload onto `ge-job-<uuid>` as the next version (`promote_secret`, checking
  exact match against the prior ungraded payload, reusing an equal latest version on retry, and
  never recreating a missing secret), deletes `ge-job-<uuid>-grader` immediately, clears
  `grader_secret_id`, and persists the exact returned version resource name in
  `GcpBatchHandle.grader_secret_version` (recovering the concrete version via
  `resolve_secret_version` if interrupted after deleting `-grader`, STA-1597). The grader phase
  requests that exact version across retries rather than `/versions/latest`. After promotion, a
  rolled-back pre-split worker ignores `grader_secret_version`, falls back to reading
  `ge-job-<uuid>/versions/latest` (subject to any Secret Manager `latest` alias lag on
  pre-split workers), and cleans up `ge-job-<uuid>` normally; before promotion, drain
  in-flight separated `start.sh` agent phases before rolling back to a pre-split worker (same
  drain rule as ADR-0036), as any leftover `-grader` secret stays worker-only until a newer
  worker reconciles. Another run's launcher could still read `ge-job-<uuid>` while the grader
  runs, as could an access token that this one copied off its machine and that has not expired:
  every running job on the shared account is open that way (TM-27). An ordinary run keeps one
  secret: its agent has no such reach, and a task's Compose services may use the judge's login
  in both phases. The grader drops the launcher's logins.
- `task.toml` sizes the task's own containers and not what the launcher starts beside
  them. A launch that names no machine type gets 8 vCPUs and 16 GB
  (`e2-custom-8-16384`), and one that names no disk gets 100 GB. A task that declares
  more gets a larger machine or disk. A GPU task keeps the machine of its GPU shape.
- It gets a STANDARD machine unless the launch names SPOT, whatever the deployment's
  default: Batch reruns a preempted SPOT task, which would pay for the whole team twice.
- `done.json` records no Harbor commit, because the launcher brings its own Harbor.
- A regrade runs our Harbor on the recorded trial and never the launcher. A launch
  graded in place froze no images, so its regrade admits the task as an ordinary run would
  be and takes the images from that ([STA-1597](https://linear.app/standard-environments/issue/STA-1597)).
  A task whose images cannot be approved is refused there, by name.
- The judge picked at launch is read from the run's judge rows, else its `.env` picks. A regrade by the run's
  submitter that names no other uses it, and the one saved login its `JUDGE_ENV_*`
  names picked.
- Containers the launcher keeps after it ends go with the machine.
- [ADR-0036](adr-0036-gcp-batch-job-write-isolation.md)'s per-job account is
  what would let others launch such a version.
