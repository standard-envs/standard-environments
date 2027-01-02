# `se` — the Standard Environments CLI

A **thin wrapper over `harbor`**, not a replacement for it. `se` owns
four things — the ge task profile, the submission validity gate, our grading
entry point, and platform I/O — and leaves task execution to Harbor.

Task initialization uses `standardenvs-core`'s reviewed snapshot of the pinned Harbor
scaffold, so CLI and API authoring write identical files. Task execution remains
a subprocess, and each ge task stays runnable by stock `harbor run` unless it
relies on a patch in the Harbor fork. Publishing
a task selects files by the pinned Harbor publisher's rules, held in `standardenvs-core`
without importing Harbor; the monorepo-only `se registry` commands use Harbor.
`se` depends on `standardenvs-core`, Typer and HTTPX, not on `ge-core`.

## Commands

| Command | What it does | What it shells out to |
| --- | --- | --- |
| `se task init <org/name>` or `se task init <name> --org <org>` | Write the shared pinned Harbor-native scaffold used by API authoring | — |
| `se task validate [dir]` | The validity gate — five checks, non-zero exit on failure | `harbor run -a nop`, `harbor run -a oracle`, `harbor check` |
| `se task ls` | List visible, benchmark, or owned tasks (`--scope`, `--query`, `--limit`, `--offset`, `--json`) | — |
| `se task pull <ref> [dir]` | Download a visible task version by `org/name` or UUID (`--version N`) | — |
| `se task fork <ref> [dir]` | Create a private fork of a runnable task version and check it out (`--version N`) | — |
| `se run -t <task> -a <agent> -m <model> [--jobs-dir <dir>]` | Run a task and write the `runs/` sidecar, or the directory passed to `--jobs-dir` | `harbor run` |
| `se grade [tests] [--workspace <dir>] [--output <file>]` | Score a workspace; also what a generated `test.sh` calls in-container | `ge-rewardkit` |
| `se criteria list` | Every criterion a rubric can call, built-in and ge-criteria | — |
| `se doctor` | Report which external tools are installed | — |
| `se auth --url <site>/api/ge` | Store an API key (`ge-sk-...`, from Settings > API keys), mode 0600 | — |
| `se trace live` | Follow your gateway calls as each one is recorded | — |
| `se trace ls` | List your recorded gateway calls | — |
| `se trace sessions` | List your calls grouped by key and session | — |
| `se trace recording [status\|on\|off]` | Show or change whether your calls are recorded | — |
| `se trace delete [--status\|--yes]` | Delete your saved gateway call records | — |
| `se trace env --saved-key <name> [--model <id>] [--effort <level>] [--session <id>] [--reveal-key]` | Print the shell lines that route a tool through a saved key, with a placeholder for your SE key | — |
| `se trace exec --saved-key <name> [--model <id>] [--effort <level>] [--session <id>] -- <cmd>...` | Run a command with those variables and your SE key set, and exit with its status | — |
| `se trace trial <trial_id> [--json]` | Follow a hosted trial's steps as they happen; exit 0 on complete, 1 otherwise | — |
| `se push <dir>...` | Upload Harbor's publishable files of task dirs, or folders of them, to your private My tasks; refuses symlinks and credential-shaped content, including inside shipped archives | — |
| `se push <dir>... --benchmark "Field Notes"` | Add versions to an existing private benchmark you own. The CLI checks the exact name before uploading. | — |
| `se push --allow <glob> <dir>...` | Ship reported paths you checked hold no real credential (a repo's test fixtures); each one is printed | — |
| `se push --repo <github-url> <dir>...` | Once a task has uploaded, say whether that GitHub repository is connected in Settings > Repositories, which lets Import evals refresh the tasks from its newest commit; it never connects one itself | — |
| `se push --trust <dir>... [--judge <name>] [--judge-model <model>] [--judge-effort <level>] [--judge-env-file <file>]` | Record each private version's clean local nop/oracle gate as a trust receipt; judge options apply to this check | `harbor run -a nop`, `harbor run -a oracle` |
| `se harness init [folder]` | Add harness metadata and an optional adapter starter | — |
| `se harness validate [folder]` | Check harness metadata and package contents without running it | — |
| `se harness push [folder]` | Upload a new private harness version with your saved CLI login | — |
| `se harness pull <source> <destination> [--revision <sha>]` | Clone a catalog source at upstream HEAD, or at an older commit with `--revision`, or download one of your private versions into a new folder | `git` for catalog repositories |
| `se mcp push [folder] --name <name> --group <group> --language <language> --transport <transport>` | Publish a server to the catalog; requires an admin API key | — |
| `se mcp pull <slug> <destination> [--digest <sha256>]` | Download a catalog server archive (the current one by default) and check its SHA-256 before writing | — |
| `se skills push <skills-dir>` | Upload skill folders as a private overlay for a run | — |
| `se traces push <paths>... --folder <name> [--label <text>]` | Mask and upload complete trace groups to a folder you own | — |
| `se traces ls [--folder <name>]` | List folders you can read and their trace groups | — |
| `se models refresh [--credential <id>]` | Request a new model listing for your CLI sign-ins | — |

`se registry` and `se okf` are operator-only monorepo tools. They are available
from this repository checkout; standalone CLI users should not expect those
groups.

`se run` forwards unrecognised flags straight to `harbor run` except `--yes`.
That flag grants task-controlled host-environment access, so use Harbor directly
when interactive consent is intended; only the validity gate may auto-confirm
through its sanitized launcher.

## Preview a team experiment

Run `se task team-plan path/to/task` to inspect the roster in `task.toml`.
For a task with members named lead, left and right, save this as `plan.toml`.

```toml
rounds = 3
concurrency = 3

[[axes]]
seats = ["lead"]
choices = ["lead", "left"]

[[axes]]
seats = ["left", "right"]
choices = ["lead", "left", "right"]
```

`se task team-plan path/to/task --experiment plan.toml` prints six targets
and 18 trials. The two workers share a choice. The command plans locally
without starting trials. The output omits prompts, commands and environment
variables. Add `--summary` to count distinct lineups and trials without
expanding the grid. The full JSON preview streams the targets after the counts.
The requested concurrency appears in both forms.

Each choice copies a member's CLI, command, image, model and reasoning
settings. To vary a model or reasoning level, define
`[profiles.fast]` with `source = "left"` and optional `model` and `reasoning`.
Use `fast` as a choice. Set `authored = true` to include the original,
`uniform = ["left"]` to replace all agent seats or
`mixed = [{lead = "right"}]` to replace one. Put these top-level keys before
the first table. Identical targets appear once. The workflow keeps all members.

A root `se.toml` can declare `schema = 1` and a `[tasks]` table with
`root = "evals"` and `kind = "team"`. Run `se push .` from that root.
Use an unlinked manifest and collection root. Declare each extra plugin directory under
`team/` in `[[metadata.team.plugins]]`, for example `source = "team/plugins/<name>"`.
Use forward slashes. Keep service code and secrets outside those directories.

## Edit and push a private fork

Sign in with `se auth` using a contributor API key. Fork a runnable task by
`org/name` or exact UUID, then edit the checkout and push it to My tasks.

```sh
se task fork upstream/example ./example-work
# Edit files in ./example-work and keep the [task] name in task.toml.
se push ./example-work
```

A name selects the latest visible version. Use `--version N` with a name
to select a specific version. Supply a new destination path, or omit it to
use the fork name assigned by the platform. Legacy tarball sources need a
layered version before they can be forked.

The command prints the fork name, version, and UUID once the server creates
it. If checkout fails, run the printed `se task pull` command to recover that
version. On Windows or when the checkout path is occupied, it suggests a
vacant directory named after the fork UUID. If that directory exists, choose
a new path. If the fork request could not be confirmed, check My tasks or
`se task ls --scope mine` first.

## Live gateway tracing

`se trace` reads the model calls your keys make through the gateway, with the
key `se auth` stored. It is separate from `se traces`, which uploads trace
files. A call shows once it has finished and been indexed.

Send `Session-Id: <run-id>` (or `Thread-Id`, or `X-Claude-Code-Session-Id`) to
group calls into a session. `X-Session-Id` does not group them. Filter with
`--session`, and with `--this-key`, `--key-prefix`, `--key-kind se|job`,
`--saved-key`, `--model`, `--status` and `--since` (an ISO-8601 time or a
duration like `15m`). `se trace live` prints the last `--tail` calls first (20
by default) and keeps going; `se trace ls` and `se trace sessions` print one
page. When another page remains, the next cursor is printed on stderr; pass
it back with `--cursor` and the same filters. A duration also prints the
`--since` instant to repeat, because a fresh duration would not match the
cursor. `--json` prints one JSON object per line.

Recording is on until `se trace recording off`. `se trace live` warns when it
is off. `se trace delete --yes` removes the records kept up to that request;
`--status` shows whether one is pending.

`se trace env` and `se trace exec` send a tool's calls through one of your saved
keys, so `se trace live` can show them. `--saved-key` names a live saved API key
the gateway serves; a missing, revoked, expired or unserved key is refused with
the reason. `--model` and `--effort` (`none`, `minimal`, `low`, `medium`,
`high`, `xhigh` or `max`) pin a model and a reasoning level in the route, ahead
of any `/v1`. `env` prints `export` lines with `<your SE key>` in place of the
key; `--reveal-key` prints the stored key instead. `exec` sets the key in the
child's environment only, warns on stderr when recording is off, leaves Ctrl-C to
the child, and exits with the child's status. `--session <id>` prints the `Session-Id` header a custom tool
must send, because an environment variable cannot set a header.

`se trace trial <trial_id>` follows a hosted trial's steps from its live stream
and reconnects from the last step it printed after a dropped connection. It exits
0 when the trial completes and 1 when it fails, is cancelled or has no live
preview; `--json` prints each event as one JSON object per line.

## The validity gate

`se task validate` runs five checks:

1. **`nop` scores 0.0** — a task passable by doing nothing grades nothing.
2. **`solution/solve.sh` scores 1.0** — the rubric is satisfiable.
3. **Canary GUID present** in `instruction.md`.
4. **Schema-valid** `task.toml` + `[ge]` profile, with a pinned verifier image.
5. **LLM quality check** — delegated to `harbor check`, which already ships the
   rubric the spec wanted ported.

`--skip-run` skips the nop and oracle runs but still runs the paid quality check
unless you also pass `--skip-quality`. Use both flags for a structural-only
pass in a pre-commit hook; CI should run the whole thing.

A judged rubric uses `--judge`, `--judge-model`, and `--judge-effort`. On
`se push --trust`, these options select the judge for the trust receipt only.
Supply provider material with `--judge-env-file`, an owner-owned mode-0600 JSON
`RoleCredentialChannel` (`{"env": {...}, "unset": [...]}`). Values are copied
to the verifier's one-shot private channel and never placed in argv or Harbor's
ambient environment. Automated Harbor consent is intentionally unavailable to
generic CLI callers; the validity gate owns the only `--yes` path and couples
it to that sanitized launch boundary.

## What `se task init` writes

```toml
# task.toml
artifacts = [{ source = "/app/output.txt" }]

[ge]
profile_version = "1"
review_state = "draft"

[verifier.environment]   # declaring this table is what selects separate mode
```

```dockerfile
# tests/Dockerfile -- this is how the platform image is selected
FROM ge-verifier:0.4.8
COPY . /tests
```

```bash
#!/bin/bash
# ge-rewardkit and ge-criteria are preinstalled in the pinned image.
exec ge-rewardkit /tests
```

Vanilla Harbor ignores `[ge]`, so the task stays portable. The executable
`test.sh` includes its shebang and a comment before the command; it calls
`ge-rewardkit` already installed in the pinned verifier image, so it needs no
network install when the task uses `no-network`.

### Three details to check after `se task init`

These scaffold choices are easy to miss when adapting the generated task:

1. **It does not set `[verifier.environment] docker_image`.** It looks like the
   right key and it is not: harbor then treats the image as owning `/tests` and
   skips uploading the task's own `tests/`, so grading dies with
   `/tests/test.sh: No such file or directory`. Harbor builds a separate
   verifier from `tests/` as the build context, so the image is
   selected by `tests/Dockerfile`.

2. **It does not default to `network_mode = "no-network"`.** Harbor probes the
   Docker *daemon's* kernel for the nftables support that policy needs and
   rejects the task up front when it is missing — which is the case on Docker
   Desktop for macOS. Defaulting it on makes every scaffolded task unrunnable on
   a Mac. Pass `--no-network` in Linux CI. The zero-network-install property
   comes from the pre-baked image either way; the flag only *enforces* it.

3. **It includes one sample artifact.** The scaffold declares the example
   `/app/output.txt` that its sample solution writes. Replace or extend this
   entry with every output your criteria grade:

   ```toml
   artifacts = [{ source = "/app/output.csv" }]
   ```

   A separate verifier sees only copied artifacts, never live container state.
   If the list is empty or omits a required output, the verifier grades an
   empty or incomplete workspace. `se task validate` fails a
   separate-verifier task that declares no artifacts.

## Install

```bash
uv sync                       # from the repo root; installs `se` (and the older `ge`) in .venv
uv run se doctor              # confirm harbor, ge-rewardkit, and docker are visible
```

The checkout's `uv sync` installs the pinned Harbor fork through `ge-core`; use
`uv run se doctor` to check the installed Harbor version and executable. Where
`ge-core` is not installed, `se doctor` reports both the `harbor` on PATH and the
Harbor in `se`'s own Python environment, which `se task init` needs, against the
supported release, and always fails its Harbor check: the fork prints upstream's
version, so without the checkout's pin its commit cannot be verified.
`se grade` requires `ge-rewardkit` on PATH — the case inside the verifier image
— and does not fall back to plain Rewardkit, whose judge failure boundary is
unsafe.

### Workflow tracing

This section needs `standardenvs` 0.2.4 or later.

Sign in with `se auth --url https://<site>/api/ge`. In your project, run
`se workflow connect "<workflow>"` and enter the workflow key at the prompt,
or add `--key-stdin` to read it from standard input. `<workflow>` is the name on the
Workflows page, spelled the same, or the workflow's ID. Before saving, the CLI
finds the workflow and checks the key at the saved API address. On success it prints
the workflow name, ID and address. The project file `.se/workflow.json`
stores the ID, so renaming the workflow later breaks nothing. The key stays in your
user configuration.

If you are signed out, the address is unreachable, the server is incompatible
or too old, or the key check fails, the command exits 1 and leaves the
previous connection unchanged. For a rejected key (401), check whether it
expired or was revoked. For a missing workflow or mismatched key (403),
check the workflow's name or ID and create a new key for that workflow. A key made
under Settings > API keys belongs to no workflow.

Workflow tracing is not supported on Windows yet. `se workflow status`
shows the connection, API address (or `not signed in`), last sent batch
and last uploader error. The displayed address omits the username and password.
The saved URL must be text without a query (`?`) or fragment (`#`). Otherwise
`connect` exits 1 before asking for the key. If tracing is on and a workflow
key is saved, the uploader records the error when the next hook attempts
an upload.
If status shows `invalid API address`, sign in again with
`se auth --url https://<site>/api/ge`.

A lane is a group of runs inside a workflow. Name one with
`se workflow connect <workflow> --lane <name>`. It saves the lane where it
saves the ID, in the project file or, with
`--all-projects`, in each named CLI's `standardenvs.json`; connecting again without
`--lane` removes it there. `connect` refuses a name that is blank or not printable,
is `.` or `..`, has `/` or `\`, or is over 255 bytes, before it asks for the key.

A new run takes the first lane named by `SE_WORKFLOW_LANE`, then `lane` in the
project's `.se/workflow.json`, then `lane` in the CLI's `standardenvs.json`, else
`default`. The project file's lane applies also when `SE_WORKFLOW_ID` names another
workflow. `se workflow status` prints the lane and where it is named.

Once a session has sent, it keeps the lane a file or the default gave its run, so a
change to a file moves only new sessions. `SE_WORKFLOW_LANE` applies to the process
that has it. Give every agent of a named run the same lane: share a checkout whose
file names it, or set `SE_WORKFLOW_LANE`. For a named run, `se workflow done` ends it
in `SE_WORKFLOW_LANE`, else where the calling session sent it, else in the lane a new
run takes. A plain terminal does not know which CLI's file to read, so where those
files name the lanes, add `--cli`.

To trace every project in a CLI, run
`se workflow connect <workflow> --cli claude-code --all-projects`.
Choose `claude-code`, `codex`, `antigravity`, `pi` or `grok`. Repeat `--cli` for
multiple CLIs. This sets a default without changing the current project's file
or its off switch. Keep the Claude Code plugin installed. For other CLIs,
follow the hook or extension instructions below.

You can also edit `standardenvs.json` in the CLI's user folder. Claude Code uses
`CLAUDE_CONFIG_DIR` or `~/.claude`, Codex uses `CODEX_HOME` or `~/.codex`,
Antigravity uses `~/.gemini/config`, Pi uses `PI_CODING_AGENT_DIR` or `~/.pi/agent`,
and Grok uses `GROK_HOME` or `~/.grok`. Grok's `hooks/standardenvs.json` is
a separate file. Use a regular file, replace the example values and keep
any unrelated settings.

```json
{"enabled": true, "agent_id": "editor", "api_url": "https://example.org/api/ge", "workflow_id": "12345678-1234-4234-8234-123456789abc"}
```

A nonempty `SE_WORKFLOW_ID` takes precedence over the project's
`.se/workflow.json`, which supplies the ID and lane and overrides the CLI default.
Use a UUID. `SE_WORKFLOW_SEAT` overrides `agent_id`. The command keeps an
existing seat and otherwise uses the CLI name.

On a machine with no login, such as a cloud machine, set the connection where the
agent starts, with the key from that machine's secret store:

```bash
export SE_WORKFLOW_ID=<workflow-id>
export SE_WORKFLOW_URL=https://<site>/api/ge
export SE_WORKFLOW_KEY=<workflow-key>
```

`SE_WORKFLOW_KEY` is used before a key in `standardenvs.json` or one saved by
`connect`, and goes to `SE_WORKFLOW_URL` only. With the key set and no address,
sending stops. `SE_WORKFLOW_URL` without `SE_WORKFLOW_KEY` sends no other key there:
it must match the address the key in use already has, or sending stops. A blank key or
address counts as unset. `se workflow status` names the variables it used and never prints the
key.

The key has your account's access, not only this workflow's, and commands the agent runs can
read it from the environment, as they can from a saved file. Make a key for that machine alone,
with an expiry, and revoke it under Settings > API keys when the machine is gone.

Claude Code then needs only its plugin. For Codex, Antigravity, Pi and Grok, run
`se workflow connect <workflow> --cli <cli>` once to add the hooks. With the key and
address set it asks for no login and no key, checks the key at `SE_WORKFLOW_URL` and does
not save it. With `--key-stdin` it uses your login's address and saves the key you give it.
Start a terminal session with `codex --no-daemon` or `agy --no-server`, since hooks from
their shared background process ignore these variables. If your Codex settings turn on
`shell_environment_policy`'s default excludes, commands Codex runs do not see
`SE_WORKFLOW_KEY`, so run `se workflow done` from your own shell.

If a project's file names a workflow you have a saved key for, the project
sends sessions there unless you run `se workflow off` for that project.
This applies even to a fresh clone when tracing is enabled, the project
ID wins and the key and address match.

By default, the key saved for that workflow goes to the address from `se auth`.
If the file gives a different address, sending stops. To use the file without
signing in, add `api_key` privately and use `chmod 600` on the file. Never
paste the key into chat. Unless `SE_WORKFLOW_KEY` is set, this key takes
precedence for the file's workflow and goes to its own `api_url` only. To change
that pairing with the command, remove or update the key yourself first. Without a matching key, sending stops.

Run `se workflow status --cli <cli>` to see where each value came from.
Status warns if others can read the file's key. Without
`--cli`, status reports a broken file under its CLI name, shows the other
configurations and exits 1. Use the same selector with `se workflow done`
or `se workflow pull` if the CLIs have different connections.

Run `se workflow status --check` to test the setup before you leave agents running.
It asks the server about the key and workflow, as `connect` does, and prints
`Server check: ok` with the workflow's name, or why it failed. It also prints a
`Hooks` line for each CLI, or for the one you name with `--cli`. For Claude Code it
asks `claude plugin list --json` whether a `live-traces` plugin is on in this
folder, and gives up after 30 seconds. For Codex, Antigravity, Pi and Grok it
compares the hook file with what `connect --cli` would write, and an Antigravity
hook switched off in its file does not pass. The command exits 1 when the server
check fails, when the CLI named with `--cli` is not reported installed, or,
without `--cli`, when none of the five is. It does not check Codex's hook
approval, Grok's folder trust, Claude Code's `disableAllHooks`, or whether the
shell that runs hooks finds `se`. `se` saves nothing from the check, and sending
does not depend on it.

`status` also prints `Run page:` with the run's name. In a shell where a CLI names
its session, such as the agent's own commands, it is that session's run. Elsewhere
it is the run named by `SE_WORKFLOW_RUN` in the lane a new run takes, or else the run
of the last batch tracing sent (in `SE_WORKFLOW_LANE` when that is set). It reads `none yet` until the server has
stored a batch of that run, while the connection is refused (such as no key), or
when `se` cannot tell which run is this shell's. After `done` it still shows the
ended run. When your next prompt starts a new run, it shows the new one once that
run has sent; a run named with `SE_WORKFLOW_RUN` stays ended, so its page stays.

Set `enabled` to `false` to pause this CLI in every project, even with an
environment override. Leave the file in place and set it to `true` to resume.
Each change to the file, even a seat or permissions change, discards unsent
work through the time of that change. A change to the file counts as a switch,
so an open Antigravity session sends again after its next idle stop.
Removing the file restores project and environment lookup without that cutoff.

In a connected project, run `se workflow pull <run-id> --root <directory>` to save an
ended run under `<directory>/<lane>/<folder>`; `se workflow done` prints `<run-id>`,
which is the final part of the run page address. The Workflows page groups runs by lane;
to list one lane's runs, send a key to `GET /workflows/<workflow-id>/runs?lane=<name>`,
whose `run_id`s are what `pull` takes; it returns the newest 50, and `before=<run_id>`
goes on from there. If pull says the run is not saved, wait a moment and run it again.
The `--root` option defaults to the current directory. Move any existing destination away
first. The bytes you download count toward Artifact downloads. If your prepaid
organization runs out of credit, ask an owner to add credit in Settings → Usage, then
retry.

Another program can read the saved `run.json` and its named `atif/` files there. The command
checks their hashes, retries one changed save, and reports when a run has not ended, is
not saved or is being saved again. New directories and files are private to your user.
Existing directories keep their permissions.

To send a finished run recorded elsewhere, run `se workflow push <folder> --run <name>`.
It goes to the workflow, address and key that `se workflow done` would use, from a
connected project, a CLI default or `SE_WORKFLOW_ID`, `SE_WORKFLOW_URL` and
`SE_WORKFLOW_KEY`. It takes folders or log files laid out as each CLI writes them
(`--cli` names the agent of a file whose path doesn't say and, as for `done`, picks
whose connection to use), keeps the date of the first step (a traced session doesn't
count where tracing was ever switched off or a `standardenvs.json` applies), sends files
whole, also what was said while tracing was off, and ends the run. It sends the
run-ended event only with `--run-ended`; running it again stores nothing twice.
A Claude Code sub-agent's log goes with its lead's: give the lead's log or the folder
that holds it, or the push stops and names the sub-agent's. Without `--seat`, a session
traced here keeps the seat tracing saved. Without `--lane`, the push takes the lane
tracing would: `SE_WORKFLOW_LANE`, the project file, the file of the CLI whose logs
you push, else `default`. If those CLIs' files name different lanes, give `--lane`.

A session this computer traced into the same run, itself or a session above it, goes as
tracing would send it instead, so what was said while tracing was off stays off, as does
what a change to that CLI's `standardenvs.json` discarded, and nothing more of it goes
while that file says `"enabled": false`. A session never traced here goes whole whatever
that file says. A fork's copy of its parent's turns stays out only for a fork traced into
that run, as tracing left it. Where the
session that started one is not among the files and was not traced here, that one is sent
whole and the command names it. Where tracing has been off, a sub-agent of a session
traced here needs the log of the session that started it: without it nothing of the
sub-agent is sent, and the command names it. This computer does not know what another
one traced: if tracing was off there, push its session under another run name, or
steps can be lost and others sent twice.
A session that `se workflow done` split over more than one run is not pushed into any of
those runs, since that could store part of it twice; the command names it.

A log with no step to send makes no session, so a wrong `.jsonl` does not make a run.
The command names it.

`se workflow off` stops tracing for this project for your user, even
if a CLI settings file is broken. Tracing never sends work done while it is off;
`se workflow push` sends the files you name whole, unless
this computer traced that session, or one above it, into the same run.
Connect again without `--all-projects` to resume. Once tracing is off at any point of a Claude Code or
Codex turn, nothing more of that turn is sent, sub-agents included, and sending
resumes with your next prompt. If a Claude Code session that only hooks wake is
running at a switch, it sends nothing more until you type a prompt in it. Pi skips a
turn that spans either switch, including its tool results. A prompt queued in Claude Code while tracing is off is not sent,
even if work on it starts after you reconnect. After a switch, a session's
compaction summaries and its notices that a sub-agent or background task finished
are not sent, since they can repeat private work. The agent remembers that work,
so a later reply that is sent can still mention it. If an uploaded lead session
ends while tracing is off, its next hook after reconnect sends the end unless the
session resumes. Without another hook, end the run on the run page. A wholly
private session sends nothing.

If status reports invalid tracing history, run `se workflow off` and connect
again. This discards unsent history. If you reconnect while the clock is
behind the last switch, the uploader skips work dated before that switch
and sends work dated at or after it. A reset also discards any pending batch
whose receipt was lost.

Claude Code hooks pass events to `se workflow hook` on stdin. A detached worker
waits one second per group of events. When Claude Code reports that all of a
reply's tool calls have finished, the worker sends them after that wait. Calls
made together go when the last one finishes. A later hook can finish a stopped
turn when its tool result arrives late. If the worker cannot identify a
subagent's parent, the child waits for that link, its own stop
or the lead's session end. The worker reads the lead and subagent files under
`~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`). The Claude home may
be a symlink. The worker refuses links below it. Before sending completed
steps, it masks known credential shapes, your login and workflow keys,
provider keys set in your environment, and the values of environment
variables whose names end in KEY, SECRET, TOKEN or PASSWORD. Exact masking
skips values too short or repetitive to replace safely, and may miss a
value that a tool has re-encoded, for example as base64.

If the API is unavailable, the next hook retries the outstanding batch.
Check `se workflow status` for the last error. A hook using a saved workflow key
records an error there if you are signed out. Run `se auth` to sign in. A batch refused for size
splits between steps. If one step is too large, status gives its ID and size.
A malformed batch or oversized step pauses that session.
Other sessions can still upload and the run can end.

A session also tells you in the chat when
the server refuses a send. A 401 means the key was not accepted (it expired, or
it was revoked, which deleting its workflow does too), and a 403 that it does
not open this workflow (it is for another one, or for none).
The notice asks you to run `se workflow status --check`. Claude
Code, Codex and Grok show it at your next prompt or turn end; Claude Code needs
`live-traces` 0.1.3 or later. Pi shows it at a turn's end, but not in print
(`-p`) or JSON mode; run `se workflow connect` with `--cli pi` again to get
that. Antigravity shows none, so check `se workflow status` there. A session
says it once, and again if the reason changes, or if the server refuses the key
again after taking it. Other failures show no notice. The words go to you, not
to the model.

A run is one piece of work. `se workflow done` ends the run and, from 0.2.5, sends its
run-ended event, so that refinement can act on it. What the agent
still writes in that turn is added to it, and subagents already running stay
with the run that started them. Your next prompt starts a new run, with its own
steps and token count. In connected projects where sending is on (and not in a
named run or a sub-agent), the Claude Code, Codex, Antigravity and Pi hooks
pass this instruction to the agent at session start: run
`se workflow done --cli <cli>` when the work is finished or the user says to
stop, not before and not after every answer, and do not end a shared
`SE_WORKFLOW_RUN` unless asked. An Antigravity run includes the instruction as a
system step. Grok does not give session-start hook output to the agent, so
`se workflow connect --cli grok` prints one line with the same words to add to
`AGENTS.md`. Claude Code passes it only with a `live-traces` plugin newer
than 0.1.2, as 0.1.2 discards the hook's output. For another CLI connected with an
earlier `se`, run `connect` with `--cli` again. If nobody runs `done`, the lead
session and its subagents share one run that ends with the lead and reopens on
resume; after `done`, resuming leaves the run closed until your next prompt. After `/clear`, a new
session starts a new run. A fork (`--fork-session` or `/branch`) is a session of its
own and sends only its own turns, not those copied from its parent, even if the
parent was never traced. If the fork's start hook did not run, the copied turns are
sent too. Set `SE_WORKFLOW_RUN` to group sessions under one run
(including across `/clear`), with optional `SE_WORKFLOW_SEAT` and
`SE_WORKFLOW_LANE`. Blank run and lane values count as unset. `se workflow done`
ends `SE_WORKFLOW_RUN`, or the calling session's current run
(`CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`,
`ANTIGRAVITY_ROOT_CONVERSATION_ID`/`ANTIGRAVITY_CONVERSATION_ID`, or
`PI_SESSION_ID`), or when no session variable is set (such as in a plain
terminal or a CLI shell that sets none) the project's one open run (if more
than one run is open, it ends none and lists them).
Antigravity uses the root ID first. With just a conversation ID, the command
looks up its run and lists open choices if the ID is unknown. After an
upgrade, a plain terminal counts open runs from earlier uploads alongside
newer runs. If you resume the same unnamed session after a successful
`done`, the next prompt starts a new run even after an upgrade.
Choosing a connection with `--cli` ends the shared run for every CLI in
the project on this machine.
If the command says it saved the end, the uploader retries once
the platform has a batch from the lead or a subagent, even if the next run
has started.

To show counts on the run row before refinement, pass the report as one JSON argument.

```bash
se workflow done --outcomes '{"counts":{"outcome":2,"round":3,"finding":1,"reopen":0,"regression":0,"mistake":0,"wrong":0},"seats":[]}'
```

Include all seven nonnegative integer counts. For a breakdown, each object in
`seats` has the same seven fields alongside `seat` (a name), `models` (an array of
names) and `pr_rounds` (a nonnegative integer). Omit extra fields. Use valid Unicode
without NUL for both labels. Keep home paths out of seat names and paths or
environment names out of model labels. The CLI masks a seat or model name that
contains a recognized credential before sending the report or saving it for retry.
The first report supplied for a run stays in place on retries.

Reusing a run name joins the existing run, so choose a new name for each run.
After `done` on a named run, further work is added without reopening it, also from a
session of the same project on that machine that joins later, and
`status` reminds you to set a new `SE_WORKFLOW_RUN` for new work.

#### Codex

Run `se workflow connect <workflow> --cli codex` to connect the project and add nine
hooks to `~/.codex/hooks.json` (or `$CODEX_HOME/hooks.json`). Your own hooks stay as
they are and ours go after them. Without `--cli`, `connect` leaves your Codex settings
alone. If only the hooks cannot be written, `connect` says so and the project stays
connected. Codex runs a new hook only after you approve it: open Codex in the project
and, when it asks or under `/hooks`, trust the nine that end in `workflow hook codex`
or `workflow hook codex --session-start`.
Approving during a session, or resuming an older one, sends earlier turns
subject to the switches and file cutoff above.
Codex ties approval to a hook's place in the list, so approve again if you add or remove
a hook above ours. The hooks keep the Python, the `se` package and the user package
folder that `connect` ran with, and ignore other Python settings. If you move to another
`se` installation, connect again: that updates our hooks where they are, and Codex asks
you to approve them again. Anyone who can write to a project can still change a `se`
installed inside it.

The hooks run at session start (with `--session-start` and a 5-second timeout,
passing the run-end instruction to lead sessions), at each prompt, after each
tool result and model reply, at each stop or interrupt, when a sub-agent starts
or stops, and at session end.
Finished replies reach the run page about a second later. A reply you stop part-way
counts as zero tokens, as in Codex's own total. Sub-agents show under the agent that
started them while they work. A long command shows once it finishes. Going back to an
earlier message ends the run until your next prompt, keeps the steps already sent and
adds the new ones after them. The end can arrive about a minute after you quit. If a run
stays open after `/clear`, end it on the run page.

Plain `codex` runs every terminal's hooks in one background process that keeps the
settings of the terminal that started it. Hooks from that process ignore
every `SE_WORKFLOW_` variable: the
workflow comes from `.se/workflow.json` or the Codex default. Each lead session
is its own run. To join a
named run, set them and start `codex --no-daemon`. A named Codex run needs a terminal,
so `codex exec` in a script or CI is its own run: it keeps `SE_WORKFLOW_KEY`
and `SE_WORKFLOW_URL` if both are set, and `SE_WORKFLOW_ID` with them, and ignores the
other variables, so only a file can name its lane. `se workflow status` does read
`SE_WORKFLOW_ID` and `SE_WORKFLOW_LANE`, and `se workflow done` reads the ID, run and
lane. Both read the key and address. Unset those
before you check or end a run that ignored them. In the background process, exact
masking covers only what it started with: its provider keys, and the values of
environment variables whose names end in KEY, SECRET, TOKEN or PASSWORD. Known
credential shapes and your login and workflow keys are masked too. Exact masking skips
values too short or repetitive to replace safely, and may miss a value that a tool has
re-encoded, for example as base64. The worker reads only the session files Codex names,
under `sessions` in that Codex folder.

#### Antigravity

Run `se workflow connect <workflow> --cli antigravity` to add workflow hooks
(`SessionStart`, `PostInvocation`, `PostToolUse` and `Stop`) to
`~/.gemini/config/hooks.json`, keeping your existing hooks. Trust the project in
Antigravity, then work in `agy`. The worker reads only the named transcript in the
Antigravity folder. Token totals include cached input when the log reports it.
A running tool call shows once it has finished, with its result attached under the call
by step index (unmatched results appear separately), and
subagents show under the session you started. Without a named run, `/clear` starts a
new run; resume continues the existing session. A Stop does not end the run: use
`se workflow done` or **End run** on the page. A canceled reply appears after your next
prompt finishes; if you close Antigravity right after canceling, that reply is not sent.
If work spans a tracing switch,
sending waits until Antigravity reports that session idle; steps already sent stay,
and an idle stop while tracing is off also counts. Antigravity records without fractional timestamps
in the same second as `connect` or `off` are not sent.

Antigravity hooks use the `SE_WORKFLOW_` variables from their own terminal process.
Hooks from a shared server or an unreadable caller ignore them, so each lead session
uses the project file or the Antigravity default and starts its own run. Hooks from a
headless process keep `SE_WORKFLOW_KEY` and `SE_WORKFLOW_URL` if both are set, and
`SE_WORKFLOW_ID` with them, ignore the other variables, so only a file can name their
lane, and start their own run.
`se workflow status` still reads `SE_WORKFLOW_ID`, `SE_WORKFLOW_SEAT` and `SE_WORKFLOW_LANE`.
`se workflow done` reads the ID, run and lane. Both read the key and address. Unset those overrides before checking
or ending a run that ignored them. The installed hooks keep the Python, the `se`
package and the user package folder that ran connect. Run connect again after moving
installations. Anyone who can write to a project can change a package installed inside it.

#### Pi

Run `se workflow connect <workflow> --cli pi` to connect the project and write
one extension to `~/.pi/agent/extensions/se-workflow.ts` (or
`$PI_CODING_AGENT_DIR/extensions/se-workflow.ts`). Without `--cli`, `connect`
leaves Pi alone, and other extensions and Pi's settings stay as they are. Pi
loads the extension when it starts: start Pi again or run `/reload` in an open
session to load it. There is no separate approval prompt. The extension keeps the
Python, the `se` package and the user package folder that `connect` ran with, and
ignores other Python settings. Run connect again after moving installations.
Anyone who can write to a project can change a package installed inside it. The
extension runs that hook command detached at session start, after each model or
tool turn, and at shutdown, so finished replies reach the run page about a second
later. Before the first prompt of a session (and again after compaction), it calls
`workflow hook pi --session-start` with a 2-second limit to inject the run-end
instruction as a hidden message. If that call fails, the next prompt tries once
more. A long command shows once it finishes. Quitting or `/new` sends the last steps
and ends the run; resuming or `--continue` reopens it. A fork or clone does not
resend records copied from the parent before its new session header. If a turn
crosses a tracing switch, replies and tool results after the switch are skipped
until your next prompt. The
`SE_WORKFLOW_` variables are seen by the extension's hooks, so named runs, lane
and seat work as they do for Claude Code. Pi uses the same workflow ID precedence.
The worker reads only the session file the extension names
under `$PI_CODING_AGENT_SESSION_DIR` or the agent folder's `sessions`, never
through a link. `--no-session` has no session file and sends nothing. Tracing has
these Pi limits: a `--session-dir` passed only on the command line, or a
`sessionDir` Pi setting, is not traced (set `PI_CODING_AGENT_SESSION_DIR`
instead), a killed session stays open until
you end it on the run page, `!` shell commands are not shown, and tokens spent on
compaction are not counted.

#### Grok

Run `se workflow connect <workflow> --cli grok` to connect the project and add nine
hooks to `~/.grok/hooks/standardenvs.json` (or `$GROK_HOME/hooks/standardenvs.json`).
Your other hook files under `hooks/` and any existing entries in `standardenvs.json`
stay as they are. Without `--cli`, `connect` leaves your Grok settings alone. The
installed hooks keep the Python, the `se` package and the user package folder that
`connect` ran with, and ignore other Python settings; run `connect` again to update
them in place after moving installations. Anyone who can write to a project can change
a package installed inside it. Grok holds back even personal hooks until you trust the
folder: open Grok in the project and accept the folder trust prompt, run
`/hooks-trust`, or start Grok with `--trust`.

The hooks run at session start, at each prompt, before and after each tool call (and on
tool dispatch or MCP failures), at turn stop (including cancelled and failed turns), and
at session end (in-turn hooks detach at once; `SessionEnd` uses `--wait` with a
10-second timeout so the final end request finishes before Grok's daemon exits, and
exit can wait up to 10 seconds when the server does not answer). Grok does not give
session-start hook output to the agent, so `se workflow connect --cli grok` prints a
line with the run-end instruction to place in `AGENTS.md`. Grok's transcript
holds prompts, assistant text and tool calls, never tool results, and rewrites the
active assistant record in place as calls are added. The worker therefore holds the
trailing assistant record until `Stop` (`end_turn`) or until a later record follows it
with all of its tool results received, and keeps each tool result on your disk under
`se`'s private config folder, masked before writing, until it is joined by `toolUseId`
and confirmed by the server, then deletes it (and cleans up any unjoined results when
session end is confirmed). A session that ends while tracing is off, or is killed
before confirmation, keeps its masked results on your disk until you resume it with
tracing on. `toolResultTruncated` can be true with nothing missing, so
results are kept whole and never labelled cut on that flag.

Grok hooks inherit the terminal's `SE_WORKFLOW_` variables. `--continue` resumes with the same
session ID and reopens the run. A fork (`--fork` or `/fork`) sends only its own turns, not
those copied from its parent, even if the parent was never traced. If Grok's record of
the parent or the parent's transcript is missing, the copied turns are sent too. The
worker reads only the transcript Grok names under
`agent-host/projects/<project>/agent-transcripts/<session>/<session>.jsonl` inside your
Grok home, never through a link, and that session's
`agent-host/sessions/<session>/usage.json`, where Grok writes the model and the tokens
of each finished turn. A turn's tokens go out when it stops, once, and a turn whose text
is not sent (copied into a fork, or done while off) is not counted. The counts are per
turn, not per step, so Grok sessions show tokens but no estimated cost. Grok's
transcript lines carry no timestamps, and `se workflow off` relies on the installed
hooks observing turns to exclude work done while off or crossing a switch. Sub-agents
were not observed in Grok 2.0.25 and are not tracked.
