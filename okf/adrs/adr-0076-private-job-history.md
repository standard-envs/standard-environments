---
type: adr
title: "ADR-0076: Keep imported job history separate from task versions"
description: "Attach private Harbor output to the owner's task family through ordinary submissions."
resource: "services/api/src/ge_api/services/task_history.py"
tags: [adr, harbor, evaluations, storage]
status: stable
timestamp: "2026-12-25"
sources:
  - "services/api/src/ge_api/services/task_history.py"
  - "services/api/src/ge_api/services/bundles.py"
  - "services/api/src/ge_api/services/history_score.py"
  - "services/api/src/ge_api/services/imported_runs.py"
  - "services/api/src/ge_api/services/trial_policy.py"
  - "packages/ge-cli-core/src/ge_cli_core/job_history.py"
  - "services/api/src/ge_api/services/upload_sessions.py"
  - "services/api/src/ge_api/services/repo_imports.py"
related:
  - "okf/architectures/run-submission.md"
  - "okf/architectures/repo-imports.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1070"
---

# ADR-0076: Keep imported job history separate from task versions

[STA-1070](https://linear.app/standard-environments/issue/STA-1070) requires
CLI push and repository imports to preserve completed attempts. The same
trial may arrive through both. Some older grades have no task lock or no matching retained task version.

## Decision

Read local jobs on CLI push, including uncommitted files. GitHub imports
read only the chosen commit. For a mapped team package, use the launcher
root even when the caller names its inner task. Use the task root for an
ordinary task. Read its jobs separately. Store evidence in shared CAS
and project private external submissions through Harbor ingestion. Scope
source IDs to the owner and family. Preserve the execution and grader digests
independently of the commit that supplied the files. Attach a regrade to
the source execution and omit copied agent usage from its grade. Where Harbor marked an attempt's
recorded rewards invalid, the import hands them to ingest, which withholds them and writes no reward
row (2026-12-24, STA-1572).

Find the version an import ran from the hashes Harbor wrote into its files (2026-12-25,
[STA-1589](https://linear.app/standard-environments/issue/STA-1589)). A push adds our stamp to a
package's stored `task.toml`, so a run of the owner's own folder records a digest that no stored version
has. The importer first looks for the lock's task digest among the stored ones. If no version has it,
`authored_hashes` hashes each version's task folder as the owner has it: without our stamps and the
launcher's files, with the `launcher_files` overrides back in the task. It follows Harbor's rules for a
root `trajectory.json` and for a `.harborignore`, which our stored digest does not
([ADR-0030](adr-0030-cli-pypi-packaging.md)). The importer compares the lock's digest with those. A run
whose lock names no digest is compared by Harbor's `task_checksum` instead. A regrade takes the version
of the run it regrades when that is known. Its own checksum is of the task that graded it, so the
importer does not use it.

Harbor's digest leaves some files of the folder out, a team plugin among them, and its checksum counts
those too. So two versions of one digest can hold different plugins, and the importer tells two cases
apart:

- **Proven files:** a version gives every hash the run recorded, or the digest is a stored one. A stored
  digest proves an ordinary task's files, but not a team task's (tagged `team-harness`). A pulled team
  task without a launcher keeps the stamp a push added, so its digest stays the stored one after a plugin
  is edited. A team task's run therefore also needs the checksum of the stored folder, which a hosted run
  has. The importer names the version found, the earliest when several differ only in their launcher. The
  run can be compared if its lock names a digest and it has a complete grade.
- **The digest alone:** the checksum proves nothing more. For a stored digest the importer names its
  version. For any other it names the earliest version with that digest, only if all of them hold the same
  files apart from the launcher, else the version stays unknown. Such a run is never compared: it keeps
  its own row and counts toward no `pass@k`.

The checksum matches no version when the folder held anything the push did not, such as a `__pycache__`,
a plugin copy that a launcher makes before Harbor starts, or a `jobs/` folder inside the task. The
importer cannot tell those from a plugin that was edited after the push. A run of a plugin that was
edited and never pushed therefore shows the version that was pushed, on a row of its own. So does every
run of a team task that keeps `jobs/` in its own folder, edited or not. The importer does not ask an
ordinary task's run with a stored digest for its checksum, because its `jobs/` folder changes it too.

The run's record says in `exact` whether its files were proven. A regrade takes `exact` with the version
of the run it regrades: `comparable` cannot answer for it, since it is also false for an original that
nobody graded. A regrade whose original has no version has only the digest to go by. Once a version is
stored, a repeated import looks for no other, so it never makes such a run comparable.

The importer reads the versions' files in version order, each version once an import, and reads no
further than a version that proves the run's files. A run that no version matches makes it read all of
them. The hashing runs in worker threads, off the API's event loop: for 7 versions of 9,287 entries it
had blocked the loop for up to 750 ms at a time (measured 2026-12-25). It reads the stored folder's
checksum once an import for each team version whose digest a run names.

Finding no version does not prove that the files were never pushed. A launcher that changes a file the
digest counts leaves the version unknown. So does a `__pycache__` in `tests/` when the task has a
`.gitignore` that does not name it, since Harbor then skips its default ignore list. The importer skips
a version whose stored files it cannot read.

A team run's import also reads the trial's `agent/hub` lifecycle, usage and message files and its
seat trajectories, with hosted ingest's parser and read bound, for its seat rows and hub usage
(2026-12-23, [STA-1077](https://linear.app/standard-environments/issue/STA-1077)), and in a task with
steps the same files of each step (2026-12-24, STA-1073). The import's own usage adds up each step's
`usage.json`, and leaves out a figure that one of them lacks. `result.json`
alone names the seats when those files hold no team evidence. Importing the same files again fills
the stored seat rows the same way. It replaces a seat's tokens, cost and number of unpriced calls together
when the files hold any of them (2026-12-25,
[STA-1592](https://linear.app/standard-environments/issue/STA-1592)), and empties no other value. It also
fills in a version the first import could not name, and files the run and its trial under it.

It also sets the token totals of the trial, the run and the cost record to what a first import of those
files stores (`task_history._fill_team_totals`, 2026-12-25, STA-1592). Both use the token rule in
[run outcome classification](../architectures/run-outcome-classification.md) (`_team_tokens`), which also
says when there is no total and only a known part. When the totals and the stored usage summary are right
already, neither is written again. The trial's and the run's cost, grade and status do not change. A
deleted run is left alone, and a regrade reads none of these seat files.

A record says in `exact` whether the run's files were proven. An older import has a version but no
`exact`, since a stored digest alone named it. Importing the same files again proves them by the rules
above, or not, and stores the answer once. A regrade imported before that is not compared, and stays so;
one imported beside its original takes the original's answer. **An older run keeps its comparison until
its files are imported again, even if a team's plugin was edited.** On 2026-12-25 the site owner's newest
6,000 runs held 7 uploads, none with a version. Other users' uploads were not visible that way.

Each seat's planned role, harness, model and effort come from the roster in the `task.toml` of the version
that ran (`_roster`, 2026-12-25, [STA-1591](https://linear.app/standard-environments/issue/STA-1591)), on a
first import and on a repeated one. This includes a custom launcher that declares seats in the trial
or a step ([STA-1837](https://linear.app/standard-environments/issue/STA-1837)). A version named by the digest alone gives its roster too, since the
digest counts `task.toml`. A launcher that changes the roster before Harbor starts changes the digest and
the checksum, so such a run matches no version. A run whose version is unknown gets no plan, and a regrade
keeps no seats.

List an import beside the owner's hosted runs (2026-12-22,
[STA-1077](https://linear.app/standard-environments/issue/STA-1077)). Two rules decide what is graded.
`completed_graded_run()` refuses every import and still decides rankings, what a visitor
sees, deletion protection and the attempt backfill. `listed_graded_run()` admits a
completed graded run or any import. "Imported attempts" in
[run outcome classification](../architectures/run-outcome-classification.md) lists each read
that uses it and what else that read applies. Neither rule grants access. An import is
owner-only, so `job_evidence_allowed` passes it for its submitter alone, and an admin who
did not submit it is refused.
A run row carries the import's own facts in `RunRead.imported`: its trial, label, points,
version or execution digest, models and comparison key. Spend the import recorded is
`usage_usd` there and is never added to the run's `cost_usd`.
A trial summary (`RunTrialSummaryRead.imported`) carries the same record, so a group can show its
best attempt before the page that lists its run loads.

## Consequences

A history-only change keeps the task version. For an existing owner, family and
source trial ID, a different trial subtree digest is a conflict. Keep the
first record regardless of which transport supplied it. A regrade that
disagrees with its source execution digest also conflicts. Only the owner can see raw evidence. A historical snapshot can
show its awarded points without a verified execution version. Controls,
unresolved versions and attempts whose lock names no task digest stay out of
comparisons. A control still counts as a graded trial in
its owner's counts, as a hosted control does (decided 2026-12-22, STA-1077). A regraded original stays listed: its run
row names its trial in `imported.trial_id` after the regrade empties `trial_ids`. Unit dimensions contribute one
point each, and a team grader's declared [seat scores](adr-0111-team-agent-analytics.md) contribute none. A weighted rubric contributes the sum of earned criterion points.
An explicit verifier total counts once. Client-supplied grades never enter
public rankings. The importer counts a trial as incomplete if a metadata
file exceeds Harbor’s existing verifier details read limit. The raw files
remain in private storage. Both import paths read the locks first to identify
regrades. The importer queues only their job and trial names, then reads and
saves one regrade at a time after processing the originals.
