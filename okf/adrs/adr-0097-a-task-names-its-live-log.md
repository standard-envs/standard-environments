---
type: adr
title: "ADR-0097: A task names the one log its runs show live"
description: "A task can name one file in its trial's folder; while a run is live, the existing live preview carries that file in place of the agent's own output, and once the run has ended its pages read the stored file."
resource: "packages/ge-core/src/ge_core/live/task_log.py"
tags: [adr, live-events, tasks, teams]
status: stable
timestamp: "2026-12-24"
sources:
  - "packages/ge-core/src/ge_core/live/task_log.py"
  - "packages/ge-core/src/ge_core/live/publisher.py"
  - "packages/ge-core/src/ge_core/live/native_tail.py"
  - "services/api/src/ge_api/routers/authoring.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "web/src/components/live-log.tsx"
  - "web/src/app/(app)/tasks/[id]/workbench.tsx"
  - "web/src/app/(app)/trials/[id]/trial-review.tsx"
related:
  - "okf/schemas/task-toml.md"
  - "okf/architectures/live-events.md"
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1581"
  - "https://linear.app/standard-environments/issue/STA-1587"
  - "https://linear.app/standard-environments/issue/STA-1624"
---

# ADR-0097: A task names the one log its runs show live

The live preview reads one file for each trial, the agent's own output. A team has no such
file, so its page showed no text until the run had ended. A task that starts several
programs can write one log for all of them. On 2026-12-24 the principal asked, for
[STA-1581](https://linear.app/standard-environments/issue/STA-1581), that the task page
shows such a log as it is written, with a filter for each source and Cancel beside it.
On 2026-12-25 the principal asked, for
[STA-1624](https://linear.app/standard-environments/issue/STA-1624), that the log stays
readable once the run has ended.

## Decision

A task names the file in its `task.toml`:

```toml
[metadata.ge]
live_log = "agent/team.log"
```

While a run is live, the live preview reads that file of the trial's folder in place of the
agent's own output. `agent/team.log` is what the task's container writes as
`/logs/agent/team.log`. A program that starts the containers itself can write its log beside
that folder, and the task names it the same way: `live/combined.log`. The file takes the path
that raw agent output takes today. There is no new route, event, table or stored file.

Once the run has ended, the task page and the trial page read that same file from the
trial's stored folder. A page asks for it with `task_log=true` on
`GET /trials/{id}/artifacts` and on that route's read and download, which then have it as a
trace of kind `task-log`. The flag is off by default, so no other reader of the list meets a
new kind.

| Question | Decision |
|---|---|
| Who may use it | Any task. No task, team or program is known by name. |
| What the value may be | One folder of the trial's own folder and one file in it, both plain names. Not `verifier/`, whose files have rules of their own on who may read them. Any other value names nothing, and the run shows its agent's output. No launch is refused for it. |
| What cannot happen | The file cannot be outside the trial's folder. Neither the folder nor the file is followed when it is a link. |
| Which agent may run | Any. The agent's name is not checked when the task names a log, so a launcher may give its agent as `module:Class`. |
| A task with one agent | The log takes the place of the agent's steps while the run is live. The recorded trial has the steps, and `Transcript` shows them once the trial is stored. |
| Which version's name counts | The version the trial ran, read from its stored `task.toml`. A version that names no log has none, whatever a later version says. An imported trial whose version is unknown (`imported_history.version` is null, [ADR-0076](adr-0076-private-job-history.md)) names none, even when filed under a newer task version. |
| Who may read it | Whoever may read the run's logs (`job_logs_readable_to` and `trial_evidence_allowed`, never campaign-board or public-task trace visibility grants), also after its end. That is the one named file; the rest of the run folder keeps its own rule. |
| What is masked | The run's own secrets, and text shaped like a credential, before the text leaves the machine. The stored file is masked the same way as it is served. The page masks credential shapes once more, as a transcript does. |
| How fresh it is | On the cloud lanes, a write to the file is published as it happens. On the Docker lane, the worker reads the files when the job's row wakes it, as it does for an agent's own output, so new lines can wait until the run ends. |
| When the page loads it | Only while the `Live log` tab is open. The tab opens the stream and leaving it ends the request. Opening it again reads the log from its first line. |
| What the task page opens on | The log, while the run is live and after it has ended, also on a reload. A run that ended with no line in its log opens on `Logs` when it failed, else on `Transcript`. |
| When the run ends | A tab that is open keeps its text and the reader's place, also when the run fails. Its stream brings the last lines and closes, and the page opens no second one. If that stream was lost, the tab reads the stored trial's log, as one opened after the end does. If the run failed before the log had a line, the page opens `Logs`. |
| After the end | The tab is named `Combined log`, so it is not mistaken for `Logs`. Opened then, it reads the stored file and offers it as a download. A file that one read of the API returns whole (4 MiB) shows from its first line. A larger one opens with its last 4 MiB, says so, and has a `Show the whole log` button that loads all of it. A run that stored no such file, or an empty one, replays its stream, which is kept where live previews are kept: in the lane's bucket, or in the stored run folder of a Docker run. If the list of the run's files cannot be read, the tab shows the error and `Retry`, and replays nothing. The trial page shows the stored file under `combined log`, and nothing there when there is none. |
| A regrade | Its pages show the log of the run it graded when the reader passes `job_logs_readable_to` and `trial_evidence_allowed` on both runs for the exact `(job_id, trial_id)` pair (`_readable_log_trial`). Manual retries walk `retry_of_trial_id`; automatic grading retries (and non-cyclic manual retries atop them whose `source_agent_job_id` matches the root so `build_run_scrubber_for_job` covers it, with matching provenance) resolve a persisted source `Trial` only via `proven_source_identity(source_agent_job_id, source_agent_provenance)`, never from retry `external_ref` alone or the grader tree. The grader's own run stores none. Once a manual regrade (`retry_of_trial_id`) has ended and its file list settles, that list decides whether the task page has the tab, regardless of the regrade's own version (a failed list read keeps the tab). An automatic grading retry (`retry_of_trial_id` null) shows the task-page tab only when its own task version names a log. The trial page queries `task_log=true` on every stored API trial (`apiTrial`; preview trials excluded). |
| A run graded on a machine of its own | Its log is read from the agent phase's tree. The grader's tree holds none. |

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

- **Lines written after grading starts,** while the run is live. The live preview then
  follows the grader's output. The stored file has them.
- **A task with `[[steps]]`.** The live preview reads no step's log folder, for any agent,
  and after the end only a file in the trial's own folder is read.
- **The output of a second container,** unless the task writes it to the file.
- **An automatic grading retry without a verified persisted source trial.** Automatic
  retries whose `source_agent_provenance` is absent, unknown, failed, or multi-trial
  (`trial_id` null), or whose verified source has no persisted `Trial` row (such as a
  no-trial Batch source), show no combined log and never fall back to the grader tree.
- **The draft page.** It shows no live transcript of any run.
