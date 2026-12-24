---
type: adr
title: "ADR-0097: A task names the one log its runs show live"
description: "A task can name one file in the agent's log folder; while a run is live, the existing live preview carries that file in place of the agent's own output."
resource: "packages/ge-core/src/ge_core/live/task_log.py"
tags: [adr, live-events, tasks, teams]
status: stable
timestamp: "2026-12-24"
sources:
  - "packages/ge-core/src/ge_core/live/task_log.py"
  - "packages/ge-core/src/ge_core/live/publisher.py"
  - "packages/ge-core/src/ge_core/live/native_tail.py"
  - "services/api/src/ge_api/routers/authoring.py"
  - "web/src/components/live-log.tsx"
  - "web/src/app/(app)/tasks/[id]/workbench.tsx"
related:
  - "okf/schemas/task-toml.md"
  - "okf/architectures/live-events.md"
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1581"
---

# ADR-0097: A task names the one log its runs show live

The live preview reads one file for each trial, the agent's own output. A team has no such
file, so its page showed no text until the run had ended. A task that starts several
programs can write one log for all of them. On 2026-12-24 the principal asked, for
[STA-1581](https://linear.app/standard-environments/issue/STA-1581), that the task page
shows such a log as it is written, with a filter for each source and Cancel beside it.

## Decision

A task names the file in its `task.toml`:

```toml
[metadata.ge]
live_log = "team.log"
```

While a run is live, the live preview reads `/logs/agent/team.log` in place of the agent's
own output. The file takes the path that raw agent output takes today. There is no new
route, event, table or stored file.

| Question | Decision |
|---|---|
| Who may use it | Any task. No task, team or program is known by name. |
| What the value may be | One plain file name directly in `/logs/agent`. Any other value names nothing, and the run shows its agent's output. No launch is refused for it. |
| A task with one agent | The log takes the place of the agent's steps while the run is live. The recorded trial has the steps. |
| Who may read it | Whoever may read the run. |
| What is masked | The run's own secrets, and text shaped like a credential, before the text leaves the machine. The page masks credential shapes once more, as a transcript does. |
| After the end | The same tab replays the same stream. It is kept where live previews are kept: in the lane's bucket, or in the stored run folder of a Docker run. |

## What the page knows about a line

An entry starts on a line that opens with a time, or with `--:--:--`. The next word is its
source. A line that opens with no time belongs to the entry above it. The page offers a
filter for each source it finds, so a new source needs no change here. The rest of a line is
shown as it is. A log in another format is shown line by line, with no filter.

## What was not chosen

**The log and the agent's steps at once.** It needs a second cursor, a second folder in the
bucket and a second stream for each trial. No task has asked for it.

**A format with fields, such as JSON lines.** The log is also read in a terminal, and a
filter needs only the source.

## What it leaves out

- **Lines written after grading starts.** The live preview then follows the grader's output.
  The file has them.
- **A task with `[[steps]]`.** The live preview reads no step's log folder, for any agent.
- **The output of a second container,** unless the task writes it to the file.
- **The trial page.** It opens stored trials, where nothing is live. The file is in the
  trial's run folder there.
- **The draft page.** It shows no live transcript of any run.
