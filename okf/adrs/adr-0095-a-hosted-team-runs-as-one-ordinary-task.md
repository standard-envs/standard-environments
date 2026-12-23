---
type: adr
title: "ADR-0095: A hosted team runs as one ordinary task"
description: "The ordinary runner starts a team task with one agent class, so a team needs no image, contract or VM layout of its own."
resource: "services/api/src/ge_api/services/team_submission.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-23"
sources:
  - "services/api/src/ge_api/services/team_submission.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
  - "packages/ge-core/src/ge_core/runner_code.py"
  - "packages/ge-core/src/ge_core/harbor/team_contract.py"
  - "packages/ge-core/src/ge_core/ports/runner.py"
related:
  - "okf/adrs/adr-0063-team-evaluations.md"
  - "okf/adrs/adr-0080-hosted-team-harness-execution.md"
  - "okf/adrs/adr-0082-team-credentials.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/run-submission.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1072"
---

# ADR-0095: A hosted team runs as one ordinary task

On 2026-12-23 the principal asked, for
[STA-1072](https://linear.app/standard-environments/issue/STA-1072), that a hosted team
run be "plugin and play" and "follow how the other tasks work". The first design
([ADR-0080](adr-0080-hosted-team-harness-execution.md)) gave teams a private operator
image, a contract, a container per member and a VM layout of their own. It refused tasks
that an ordinary run takes.

## Decision

A team job is an ordinary job with one agent, `team-harness`. The ordinary runner starts
the task and gives Harbor one class for that agent, `team_harness.harbor:PlainTeam`, from
the private team-harness package. The class starts the message hub and the agents.

| Part | Under ADR-0080 | Now |
|---|---|---|
| Task | An accepted version with a package stamp, one Dockerfile and a separate grader | What an ordinary run of the task needs |
| Containers | The hub and each member in one of their own | All in the task's `main`; sidecars run as usual |
| Grading | On the agents' VM | On a second VM, or in place where an ordinary run does that |
| Machine | Sized for every seat and the hub | The size the task declares, its sidecars counted; GPU shapes as usual |
| Spot | A preempted VM is not rerun in place | As an ordinary run |
| Regrade | Needs the installed operator | As an ordinary run |

This replaces ADR-0080 for new launches, the container for each member in
[ADR-0063](adr-0063-team-evaluations.md), and the hub's relay of raw keys in
[ADR-0082](adr-0082-team-credentials.md). A job that stored an operator contract keeps the
old path. That code goes in a later change, once a paid run has passed.

## What turns it on

A lane takes teams when the release carries a `team_harness-*` wheel
(`release_runs_teams`). This repository never builds one, so its own releases and a
checkout run no teams. The private build that adds the wheel turns teams on, for GCP Batch
and local Docker alike. `gke` has no lane row, so it stays refused.

## What an agent runs with

The worker sends the stored roster and, for each agent with a model, the entry an ordinary
run of the same pick gives Harbor. `picked` tells the class to use Harbor's own launch in
place of the task's command.

- **A raw key** goes straight to its provider, as in an ordinary run.
- **A CLI proxy or gateway agent** gets its own key and that address.
- **A gateway key serves the model's real name.** The hub used to translate a private
  name. With no hub in between, the CLI asks for the real model, so the key has to answer
  to it. Keys stored before this change still serve the private name.
- **One of our own harnesses,** such as `archipelago-loop`, is named by its class, because
  Harbor knows no agent by that name.

## How each agent signs in

Harbor's own class signs in every agent, on a swapped CLI or on the task's default. It writes the login, key, address and settings as in an ordinary run, and it removes them as an ordinary run does. No list of CLIs is kept: the worker sends each paid agent its ordinary entry, and a CLI that Harbor learns to run works the day the pin has it.

Only the start of the CLI differs:

| The task gives the agent | What runs |
|---|---|
| a CLI and a model | Harbor's own launch |
| also plugins | the same launch, with the plugin's `wrap` words in front of the program and its `args` right after it |
| its own command line | that line, in place of Harbor's launch and in the same environment |

For the second and third row, the class finds the launch by one rule: the command that carries the agent's prompt and has its program in command position. An agent whose launch is not found is reported as not started, and the others go on. Two of Harbor's classes are known cases, `nemo-agent` (`nat`) and `kimi-cli`, because Harbor starts them from Python. With only a CLI and a model they run as Harbor starts them.

An agent left on the task's default uses the CLI that the image has (Harbor's `skip_install`), and one the image lacks is installed. A swapped agent gets the picked version, installed as Harbor does. One marked line covers agy, whose class places its saved login only while installing; it goes when the Harbor fork moves that step.

A login that a CLI renews during the run is not saved back, as in an ordinary run. The platform renews a due login before launch ([ADR-0008](adr-0008-platform-owned-subscription-refresh.md)).

Known limit: two agents on one saved login each hold a copy. If one CLI renews it during the run, the other's copy may stop working.

## One container for the whole team

The hub and every agent run in the task's own `main` container, which Harbor starts as for any other task. Sidecars, network rules, the workdir and the grader are therefore those of an ordinary run, and we keep no launcher, image or container layout of our own. Each agent has its own home, temp folder and log folder, so two agents on the same CLI, or on two versions of it, do not mix. The rest is shared: the workdir, the ports, and `/tmp` in the agents' own shells. A member's own container image from the older team form has no effect.

Harbor saves what changed in the container with the trial. The homes, sign-ins, CLIs, the hub program and its secrets are left out; the message board is saved.

## No protection between agents

All agents of a team run as the same user. An agent can therefore read another agent's files, its login and its token for the message board, and could send a message in its name. Where a task's agents run as root, an agent can also read the hub's own secrets. This is accepted, and nothing guards against it: the agents of one team work for one task and one owner, and a recorded message shows whose token sent it, not who did. A finished trial's files are cleaned of every agent's keys, as they are for a single agent.

## What is stopped when a team ends

When the task's end rule or its time limit ends the team, an agent that still runs is stopped with the programs under it: asked first, forced after 20 seconds. A program that has left its agent stays, such as a server started in the background whose shell has ended. So does whatever was left by an agent that ended by itself. An ordinary run stops neither, and a grader may need them.

## Size of the secret

One secret holds every agent's sign-in, and Secret Manager takes 65,536 bytes. A team's
secret leaves out the agents' base64 copies of Codex logins, which only a grader reads, and
is compressed. An ordinary run's secret is stored as before. The sizes below come from
made-up logins of an assumed length. The length of a real login was not measured.

| Team | Login | Before both changes | As stored |
|---|---|---|---|
| Roll Call, 11 agents | 4,000 bytes | 67,951 | 29,042 |
| Roll Call, 11 agents | 5,000 bytes | 80,279 | 35,286 |
| 11 Codex agents, a login each | 4,000 bytes | 129,667 | 43,415 |
| 11 Codex agents, a login each | 5,000 bytes | 157,651 | 53,645 |

We check no size ourselves. Past the limit, Google's refusal reaches the launch.

## One setup for one lineup

A trial's stored setup names the lineup, not the class that ran it, so the same lineup has
one setup whether the operator, a laptop or the ordinary runner ran it. Two lineups have
two ([run outcomes](../architectures/run-outcome-classification.md#hosted-team-harness-evidence-rubric-revisions-and-withheld-grades)).

## Limits

- In a task with steps, a team runs and is graded, but its Team table may lack the agents'
  traces. Harbor moves the agent folder into each step's folder, and the table reads the
  trial's own.
- A gateway agent on the task's own command, with no place in it for the effort, runs the
  bare model. The key does not serve a name that ends in an effort.
- One of our own harnesses on a raw OpenRouter key gets no prompt-cache marks from the
  platform, which an ordinary run sends (`GE_PROMPT_CACHE_MODELS`).
