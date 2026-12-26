---
type: adr
title: "ADR-0095: A hosted team runs as one ordinary task"
description: "The ordinary runner starts a team task with one agent class, so a team needs no image, contract or VM layout of its own."
resource: "services/api/src/ge_api/services/team_submission.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-25"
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
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/run-submission.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1072"
  - "https://linear.app/standard-environments/issue/STA-1565"
  - "https://linear.app/standard-environments/issue/STA-1588"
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
(`release_runs_teams`). The package is private, so a checkout, or an image built from this
repository alone, runs no teams. A release built together with the private repository adds
the wheel to its `control-plane` image ([how](../runbooks/main-vm.md#4-release)).
That turns teams on for every user, on GCP Batch and local Docker alike. `gke` has no lane
row, so it stays refused.

The worker sends every wheel its image lists with every GCP Batch job, so each job's VM
installs the team package. Only a team's job imports it. The `runtime` and `plugin-run`
images do not get it.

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

Harbor's own class signs in every agent, on a swapped CLI or on the task's default. It writes the login, key, address and settings as in an ordinary run. No list of CLIs is kept: the worker sends each paid agent its ordinary entry, and a CLI that Harbor learns to run works the day the pin has it. No login type is refused.

Only the start of the CLI differs:

| The task gives the agent | What runs |
|---|---|
| a CLI and a model | Harbor's own launch |
| also plugins | the same launch, with the plugin's `setup` once before it, its `wrap` words in front of the program and its `args` right after it |
| its own command line, on a CLI the harness has no headless line for (today Pi and the lineup's Grok) | that line, in a terminal, in place of Harbor's launch and in the same environment |

For the second and third row, the class finds the launch by one rule: the command that carries the agent's prompt and has its program in command position. An agent whose launch is not found is marked failed, by name, and the others go on. Two of Harbor's classes are known cases, `nemo-agent` (`nat`) and `kimi-cli`, because Harbor starts them from Python. With only a CLI and a model they run as Harbor starts them.

The platform copies one fact from team-harness (`group/spec.py`, `NATIVE`): the CLIs whose own command line never runs, which are Claude, Codex, Antigravity and Gemini. It needs it to say which effort a seat launched with ([ADR-0082](adr-0082-team-credentials.md#the-effort-of-a-seat-left-on-its-tasks-default)).

An agent left on the task's default gets the CLI that its plugins install, else the one in the image, else the newest that Harbor installs. A swapped agent gets the picked version, installed as Harbor does. The trial's log names the source for each agent. Agy's installer always runs, since it keeps an agy that is already there and only it places agy's login.

A plugin's `setup` can read the model address and key that Harbor's class found, as `TEAM_MODEL_PROXY` and `TEAM_MODEL_PROXY_KEY`. An agent on a saved login has neither.

A saved login is good only for the program it was made for. The lineup's Grok shows it: the task installs Grok's unified build under the name `cursor-agent`, and that build does not find a login made for the ordinary Grok. So an agent with its own command line, on a saved login, runs Harbor's CLI and launch when the task's program may be another one. The plugins still load, and the log says why.

A login that a CLI renews during the run is not saved back, as in an ordinary run. The platform renews a due login before launch ([ADR-0008](adr-0008-platform-owned-subscription-refresh.md)).

Known limit: two agents on one saved login each hold a copy. If one CLI renews it during the run, the other's copy may stop working.

## Withdrawn: a terminal setting for the agents

On 2026-12-24 this decision let a task name, as `terminal` in `[metadata.team]`, a program that every
agent's CLI started through ([STA-1565](https://linear.app/standard-environments/issue/STA-1565)). The
principal withdrew it the same day: it had been fitted to one evaluation, and the platform does not
change its shape for one. A task whose agents need terminals of their own can open them from its own
`start.sh` ([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)).

A new hosted launch of a task that still has the field is refused by name, like any field the
contract does not know. A retry copies the stored roster of its run without that check.

## One container for the whole team

The hub and every agent run in the task's own `main` container, which Harbor starts as for any other task. Sidecars, network rules, the workdir and the grader are therefore those of an ordinary run, and we keep no launcher, image or container layout of our own. Each agent has its own home, temp folder and log folder, so two agents on the same CLI, or on two versions of it, do not mix. The rest is shared: the workdir, the ports, and `/tmp` in the agents' own shells. A member's own `image` or `dockerfile` from the older team form has no effect. A launch and its preview accept it, and the runner does not get it. The preview runs the launch's check of the team's fields, so a field the launch refuses is refused by the preview in the same words ([STA-1567](https://linear.app/standard-environments/issue/STA-1567)).

When a task is graded in the agents' own container, Harbor saves what changed there with the trial, for a later regrade. The homes, sign-ins, CLIs, the hub program and its secrets are left out; the message board is saved.

## No protection between agents

All agents of a team run as the same user. An agent can therefore read another agent's files, its login and its token for the message board, and could send a message in its name. Where a task's agents run as root, an agent can also read the hub's own secrets. This is accepted, and nothing guards against it: the agents of one team work for one task and one owner, and a recorded message shows whose token sent it, not who did. A finished trial's files are cleaned of every agent's keys, as they are for a single agent.

## Reading what each agent did

A team stores a transcript for each agent, `agent/<name>/trajectory.json`, and none for the run as a whole.
Since 2026-12-25 the task page's Transcript tab has a button for each agent and shows the chosen one's
([STA-1588](https://linear.app/standard-environments/issue/STA-1588)). The buttons are named from the trial's
file list asked without its outputs, so they do not wait for an output archive to be read
([STA-1602](https://linear.app/standard-environments/issue/STA-1602)). They are not joined into one, as the
steps of a multi-step run are: the agents work at the same time, and a joined transcript would load all of
them for a reader who opens one. On one run of 11 agents the files were 3 KB to 602 KB each. The trial page
lists the same files under Traces. No new API route was needed.

## What is stopped when a team ends

When the task's end rule or its time limit ends the team, an agent that still runs is stopped with the programs under it: asked first, forced after 20 seconds. A program that has left its agent stays, such as a server started in the background whose shell has ended. So does whatever was left by an agent that ended by itself. An ordinary run stops neither, and a grader may need them.

## Size of the secret

One secret holds every agent's sign-in, and Secret Manager takes 65,536 bytes. A team's
secret leaves out the agents' base64 copies of Codex logins, which only a grader reads, and
is packed by lzma. An ordinary run's secret is stored as before. Until 2026-12-24 zlib packed
it. Zlib looks back 32 KB, so a login shared by agents further apart than that went in again
for each. The machine reads both forms.

The sizes below come from made-up logins of an assumed length and a 400-byte prompt per agent
(2026-12-24). The length of a real login was not measured.

| Team | Login | Unpacked | By zlib | As stored |
|---|---|---|---|---|
| 11 agents, 11 logins | 4,000 bytes | 59,646 | 38,070 | 38,460 |
| 11 agents, 11 logins | 5,000 bytes | 70,646 | 46,425 | 46,892 |
| 40 agents, 12 logins | 4,000 bytes | 215,987 | 135,469 | 50,744 |
| 40 agents, 12 logins | 5,000 bytes | 255,987 | 165,800 | 59,944 |
| 40 agents, 40 logins | 4,000 bytes | 215,987 | 135,472 | 136,612 |
| 40 agents, 40 logins | 5,000 bytes | 255,987 | 165,803 | 167,244 |

So the number of agents hardly matters, and the number of different logins does: forty do not
fit. We check no size ourselves. Past the limit, Google's refusal reaches the launch.

## One setup for one lineup

A trial's stored setup names the lineup, not the class that ran it, so the same lineup has
one setup whether the operator, a laptop or the ordinary runner ran it. Two lineups have
two ([run outcomes](../architectures/run-outcome-classification.md#hosted-team-harness-evidence-rubric-revisions-and-withheld-grades)).

## Limits

- A gateway agent on the task's own command, with no `{reasoning}` in it, runs at its CLI's
  default effort. The key does not serve a name that ends in an effort, unless its list
  holds that name whole and the command takes `{model}`
  ([ADR-0082](adr-0082-team-credentials.md#the-effort-of-a-seat-left-on-its-tasks-default)).
- One of our own harnesses on a raw OpenRouter key gets no prompt-cache marks from the
  platform, which an ordinary run sends (`GE_PROMPT_CACHE_MODELS`).
