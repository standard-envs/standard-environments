---
type: adr
title: "ADR-0098: Launch a team package from its own start.sh"
description: "The person who added a package version may run its start.sh on the run's own Batch machine in place of our Harbor."
resource: "packages/ge-core/src/ge_core/gcp_batch/start_sh.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-24"
sources:
  - "packages/ge-core/src/ge_core/gcp_batch/start_sh.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "packages/ge-core/src/ge_core/models/start_env.py"
  - "packages/ge-core/tests/test_gcp_batch_start_sh.py"
  - "packages/ge-cli-core/src/ge_cli_core/repo_manifest.py"
  - "services/api/src/ge_api/services/owner_trust.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/src/ge_api/services/start_env.py"
  - "services/api/src/ge_api/services/team_submission.py"
  - "services/api/tests/test_start_sh_launch.py"
  - "services/api/tests/test_start_sh_picks.py"
related:
  - "okf/adrs/adr-0036-gcp-batch-job-write-isolation.md"
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/security-threat-model.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1565"
  - "https://linear.app/standard-environments/issue/STA-1585"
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

The Batch agent phase restores the package's own layout and runs `start.sh` in a
container of the runner image, with the machine's Docker socket. The phase runner
starts that container where it would start Harbor, so Stop, the time limit, the
exit code and shipping stay as they are. The package's `jobs` folder
is the phase's job folder. Everything else in the package stays on the machine and
is deleted when the launcher ends.

Empty `args` become `--yes --job-name <job id>`. Given ones are passed word for
word. A launcher that names its own job folder has that folder renamed to the job
id after it ends, when it is the only one. Until then the live steps are read from
it under its own name.

The job is graded in place: the launcher runs its own verifier.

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

The person picks this run's agents and judge in the task page's team panel, as for any
team run. Submit takes `team_lineup` beside `start_sh` and turns each agent's pick into
what a launcher already reads. A harness, model or effort becomes that agent's changed
fields in the job config's `start_sh.members`. A login becomes entries of `start_sh.env`,
so it travels as every other login there does. The machine sets the fields in the run's
own copy of `task/task.toml` before `start.sh` starts. With no `members` it does not open
that file, and the stored version never changes. The judge needs no field: the page writes
it to `start_sh.env`. An agent nobody changed keeps the package's CLI, model, effort and
login.

Such a job has no `job_team_seats` rows, since only the changed agents are in its config. When
its results are stored, `_job_roster` (`services/results.py`, STA-1591) takes the plan from the roster in the stored version's
`task.toml` with `start_sh.members` laid on top, so each agent's role, harness, model and effort
are stored as they started. A grading takes the plan of the run it grades. A job that names no one
stored version, or whose version cannot be read, gets no plan and shows none. Those agents
still give the run no leaderboard configuration, which needs the frozen rows.

The names a login is written under are the same for every package. The Import from GitHub
guide lists them for package authors. A launcher that does not read a name ignores that pick.

## Who may launch

A launcher with the Docker socket controls its machine, and that machine holds
the shared runner identity (TM-27 in the
[threat model](../architectures/security-threat-model.md)). So only the person who
added the exact version may launch it. An admin may not. Submit answers 409 to
anyone else. A retry is open to the job's submitter alone, who is that person.

## Consequences

- It runs on the `gcpbatch` lane only. The local Docker lane has no machine to
  give the launcher.
- Submit neither checks nor freezes images, since the launcher builds and pulls
  its own. Our Compose policy is not applied either.
- `task.toml` sizes the task's own containers and not what the launcher starts beside
  them. A launch that names no machine type gets 8 vCPUs and 16 GB
  (`e2-custom-8-16384`), and one that names no disk gets 100 GB. A task that declares
  more gets a larger machine or disk. A GPU task keeps the machine of its GPU shape.
- It gets a STANDARD machine unless the launch names SPOT, whatever the deployment's
  default: Batch reruns a preempted SPOT task, which would pay for the whole team twice.
- `done.json` records no Harbor commit, because the launcher brings its own Harbor.
- A regrade runs our Harbor on the recorded trial and never the launcher. Since the launch
  froze no images, the regrade admits the task as an ordinary run would be and takes the
  images from that ([STA-1597](https://linear.app/standard-environments/issue/STA-1597)).
  A task whose images cannot be approved is refused there, by name.
- The judge picked at launch is read from the run's `.env` picks. A regrade by the run's
  submitter that names no other uses it, and the one saved login its `JUDGE_ENV_*`
  names picked.
- Containers the launcher keeps after it ends go with the machine.
- [ADR-0036](adr-0036-gcp-batch-job-write-isolation.md)'s per-job account is
  what would let others launch such a version.
