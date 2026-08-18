---
id: 013
title: Backfill the existing Harbor job runs and close the trial-ingest gaps
spec: "§7.1 category A, §3.3, §8.7 item 3"
depends_on: [006]
estimate: S
---

## Context
Job and trial ingest is built: `ingest_job` walks a Harbor job directory, `results.py`
upserts on Harbor's own ids, promotes token/cost totals from
`TrialResult.compute_token_cost_totals()`, flattens `verifier_result.rewards` into
`trial_rewards` (namespacing per-step rewards), and classifies trial directories that have
no `result.json` as `incomplete` rather than dropping them. What is missing is coverage:
at the start of this ticket the database held **7 trials and 7 reward rows**, all of them
010's gate runs, while `/Users/djb/Projects/datasets/jobs/` holds 22 job directories.
Trials that do not resolve to a task are also unaudited, and that join is the whole point
of D11.

**Amended — the job directory.** The ticket originally named
`/Users/djb/Projects/datasets/data/harbor/jobs/`. That is the wrong tree: it holds 3 job
directories and 1 trial result, for an unrelated job. The real corpus output is
`/Users/djb/Projects/datasets/jobs/` — 22 job directories, 49 trial directories with a
`lock.json`, 46 `result.json`, 41 `verifier/reward.json`. Every path below is retargeted.

**Amended — the baseline.** The ticket said "8 trials and 16 reward rows". Those were the
8 corpus trials from `2026-08-17__15-41-37`, and they are gone: 006's re-ingest of the
corpus (R26, truncate and re-ingest) took them with it. The measured baseline at the start
of this ticket is 7 trials / 7 rewards / 0 cost rows, all written by 010's gate ladder
through the worker's own `ingest_job_result` call. Gate trials are ordinary `trials` rows
and are distinguished by `job_submissions.kind = 'validity_gate'` and by their `nop` and
`oracle` agent names; the backfill neither touches nor duplicates them.

## Scope
In:
- Ingest every job directory under `datasets/jobs/` and record the counts.
- Report and fix trial→task resolution: `TrialOutcome.task_resolved` already computes it;
  after 003/006 the digests in `lock.json` should resolve against `tasks.digest`. Any that
  do not must be explained (pre-edit digests from before the harness change are expected —
  say so explicitly rather than leaving a silent zero).
- Assert the three category-A properties that matter, as tests over a real fixture job dir:
  `harbor_payload` round-trips the document verbatim; promoted columns match their payload
  source; `trial_rewards` has one row per reward dimension with the same values.
- Confirm the tolerant paths with fixtures: a trial dir with only `lock.json`
  (`incomplete`, "no result.json"), and one with `verifier/reward.json` but no
  `result.json` (`incomplete`, "graded but no result.json yet"). Neither may mint a row.
- Cost attribution: assert a `cost_attribution` row per costed trial, with
  `credential_source` recorded (D14 — a `byo_*` trial must be ineligible for delivery; if
  the column does not exist yet, add it here, it is one column and §5.3c names it).

Not in:
- Live trajectory streaming or ATIF rendering (§8.4i) — out of scope this wave.
- GT grades and calibration (P1).

## Acceptance
```
for d in /Users/djb/Projects/datasets/jobs/*/; do
  # 1 of the 22 job dirs (2026-08-17__14-04-15) is an aborted run holding only
  # job.log. `ingest_job` raises on a missing job result.json, deliberately --
  # a corpus artifact with no result document is not something to absorb
  # silently -- so the loop skips it rather than printing an error nobody
  # expected. Amended from the original loop, which crashed on the first dir.
  [ -f "$d/result.json" ] || continue
  uv run python -m ge_api.cli job "$d"
done
psql -U ge -d ge \
  -c "select count(*) from jobs" -c "select count(*) from trials" \
  -c "select count(*) from trial_rewards" \
  -c "select count(*) from trials t join tasks k on k.digest = t.task_digest"
```

**Amended — "match the number of `result.json` documents on disk" is not achievable from
the corpus as it stands.** 16 of the 46 trial `result.json` documents are not valid JSON.
An upstream redaction pass rewrote **every literal digit `1`** in those files as the string
`[REDACTED]`, so `"timeout_multiplier": 1.0` became `"timeout_multiplier": [REDACTED].0`
and parsing dies at line 25 of each. The marker appears 50 times in a single 4.5 KB file.
They are damaged in the source tree, not by anything here: `cmp` confirms the vendored
copies are byte-identical to the originals.

The damage is **reversible, and this was verified rather than assumed** — see Review
finding 1. This ticket does not perform the repair, because rewriting 16 files in
`~/Projects/datasets` is a change to the principal's corpus rather than to this repo. So
the achievable target *today* is **30 trials, not 46**, and the ingest must *say* which 16
it could not read rather than counting them as pending.

Restated target: **30 corpus trials ingested**, taking `trials` from 7 to 37 and
`trial_rewards` from 7 to 61 (010's 7 gate trials stay put and are neither re-read nor
duplicated). The join count must be stated and explained in the PR.

Re-running the same loop adds zero rows.

```
uv run pytest services/worker/tests/test_ingest.py services/api/tests/test_corpus_ingest.py -q
```
passes with the new fixtures named above.

## Notes
- `services/api/src/ge_api/services/ingest.py` (`ingest_job`, `_classify_trial`,
  `_ensure_submission` — reconstructs the `job_submissions` row a corpus job never had).
- `services/api/src/ge_api/services/results.py` (`read_trial_results`, which merges
  `_lock_task_digest`; `ingest_trial_result`; `_ingest_rewards`).
- Tables: `services/api/src/ge_api/db/tables/harbor.py` (`Trial`, `TrialReward`),
  `services/api/src/ge_api/db/tables/ledger.py` (`CostAttribution`).
- `lock.json` is the only place the durable task digest appears — `TrialResult.task_id` is a
  path for local runs and `task_checksum` is the deprecated dirhash. Do not join on either.

## Result

Real output, `2026-08-18`, dev database `ge`, migration head `013a1b2c3d4e`.

Before:

```
 jobs             |     6
 trials           |     7
 trial_rewards    |     7
 cost_attribution |     0
 joined           |     7
```

After the acceptance loop over all 22 job directories:

```
 jobs             |    26
 trials           |    37
 trial_rewards    |    61
 cost_attribution |    20
 joined           |    18
```

30 corpus trials added (37 total, minus 010's 7 gate trials), 54 reward rows added, 20
cost rows. Re-running the identical loop produced identical counts — 26 / 37 / 61 / 18 /
20 — so the second pass added zero rows.

Disk reconciliation, all four numbers measured rather than asserted:

| on disk | count | outcome |
|---|---|---|
| job directories | 22 | 21 ingested, 1 skipped (no job `result.json`) |
| trial dirs with `lock.json` | 49 | — |
| trial `result.json` | 46 | 30 ingested, 16 `unreadable` |
| trial dirs with no `result.json` | 3 | 3 `incomplete` |

### The join: 18 of 37, and the cut is exact

| status | trials | first job started | last job started |
|---|---|---|---|
| unresolved | 19 | 2026-08-17 14:47:48 | 2026-08-17 15:41:38 |
| resolved | 18 | 2026-08-17 16:32:48 | 2026-08-17 21:06:50 |

There is no overlap. **Every** trial from a job started at or before 15:41:38 fails to
resolve, and **every** trial from a job started at or after 16:32:48 resolves — including
all 8 of `16-58-54` and all 7 gate trials. The corpus was re-packed between those two
timestamps, so the 19 unresolved trials name bundle bytes that no longer exist under any
digest in `tasks`. This is the "pre-edit digests from before the harness change" the scope
anticipated, and it is now measured rather than assumed: 15 distinct unresolved digests, by
agent 13 `codex`, 4 `oracle`, 2 `nop`.

Nothing here needs fixing. Those runs executed content we deliberately replaced; a trial
that resolved to a *different* task would be the bug. `task_digest` is kept on every one of
them, so if the pre-edit bundles are ever re-indexed the link resolves on a re-run with no
migration — the property `test_ingesting_a_job_before_its_dataset_resolves_on_the_re_run`
already pins.

### `credential_source` (SPEC 5.3c, D14, R24, R27)

Added as a native Postgres enum in migration `013a1b2c3d4e`, NOT NULL, server default
`unknown`, indexed. Four values:

| value | meaning | delivery |
|---|---|---|
| `platform` | our LiteLLM key; spend and compute both metered | eligible |
| `byo_oauth` | the contributor's OAuth token — R24's primary path | ineligible |
| `byo_api_key` | the contributor's own provider key (R27) | ineligible |
| `unknown` | provenance not recorded | ineligible |

`byo_oauth` rather than the spec's "BYO subscription" because R24 makes OAuth the primary
credential path for both `codex` and `claude-code`, and R27 has users supplying both an
OAuth credential and provider keys — so the tier has to name the credential the run
presented, which is the only thing it can honestly report.

`unknown` is a value rather than a NULL, and it is the default. Harbor's `result.json` does
not record which credential paid, so every backfilled row genuinely does not know, and all
20 cost rows carry `unknown`. A NULL would say the same thing while letting every
`WHERE credential_source <> 'platform'` filter silently miss it — which is the direction of
error that ships an unmetered trial as a delivery. Defaulting to `platform` would be worse
still: it would assert eligibility about trials nobody metered.

This also settles the harvest's 13d objection. "Assert a `cost_attribution` row per costed
trial **with `credential_source` recorded**" is achievable on backfilled data precisely
because `unknown` is a recorded value: `test_every_costed_trial_records_who_paid` asserts
it against the real fixture, and NOT NULL makes "recorded" a schema guarantee rather than a
test.

`ingest_trial_result` takes an explicit `credential_source`; left unset it infers
`platform` from a present `litellm_key` and `unknown` otherwise. The inference only ever
runs toward ineligibility, which is what makes it safe to leave implicit. `ingest_job`
states `UNKNOWN` explicitly rather than relying on it.

## Review

Findings from doing the work, including what is not fixed.

1. **16 of 46 trial `result.json` documents in the corpus are damaged — and the damage is
   exactly reversible. Not repaired here; one command away, and the principal's call.**
   An upstream redaction pass rewrote every literal digit `1` as `[REDACTED]`, leaving
   invalid JSON at line 25 of each affected file, across five job directories (`14-04-27`,
   `14-38-20`, `14-44-58` one each; `16-21-14` five; `16-39-58` all eight). Verified in the
   bytes, not inferred from a parser message.

   The substitution is one-to-one, so `[REDACTED]` -> `1` recovers the original document,
   and that claim is checked two independent ways rather than asserted: **all 16** files
   reparse as valid JSON afterwards, and **every** recovered `config.trial_name` then
   equals the name of the directory the file sits in — a cross-check that cannot pass by
   coincidence 16 times. Corroborating instances read the same way: the recovered
   `trials_dir` is `jobs/2026-08-17__16-21-14`, matching the directory on disk.

   The repair is:

   ```
   for f in $(grep -rl REDACTED /Users/djb/Projects/datasets/jobs/*/*/result.json); do
     python3 - "$f" <<'EOF'
   import json, sys
   p = sys.argv[1]
   fixed = open(p).read().replace("[REDACTED]", "1")
   json.loads(fixed)              # refuse to write anything that does not parse
   open(p, "w").write(fixed)
   EOF
   done
   ```

   Running it and re-running the acceptance loop would take the corpus to 46 trials with no
   code change, because `ingest_job` is idempotent and the 16 would arrive as new rows.
   Deliberately not done in this ticket: it rewrites the principal's dataset tree rather
   than anything in this repo, and a data repair outside the repo under test is a decision
   to take deliberately, not a side effect of a backfill. Whoever owns
   `~/Projects/datasets` should also know the redaction ran over live artifacts at all.

   The vendored `harbor_job_partial/` fixture keeps the damaged bytes on purpose: it is the
   regression case for finding 2, and repairing it would delete the only real instance.

2. **`_classify_trial` reported a damaged result as "no result.json (trial did not
   finish)". Fixed.** `read_trial_results` skips an unparseable document and the classifier
   only checked whether a payload came back, so 16 permanently-lost trials were reported as
   pending. Added an `unreadable` status with the detail "result.json present but
   unparseable", a `JobIngestReport.unreadable` count, and a CLI line. Both still mint no
   row, so no database state changed — only what the operator is told, which is the whole
   reason the classifier exists. `test_a_corrupt_result_json_does_not_crash_the_run` was
   updated to assert the new status; its intent is unchanged.

3. **The enforcement point for D14 has no home. Deferred, deliberately, and stated.**
   §5.3c says a `byo_*` trial is ineligible for delivery and names submission time as where
   that is checked. No submission path exists to hold the check — the P0 README already
   flags this as a spec gap. What this ticket gives the rule is a *home for the fact*: the
   column is NOT NULL and indexed, `DELIVERY_ELIGIBLE_CREDENTIAL_SOURCES` is the one place
   the rule is written down, and `is_delivery_eligible` / `CostAttribution.delivery_eligible`
   make "which trials are ineligible" a query rather than an inspection. The refusal itself
   belongs to whichever ticket builds RFQ delivery. Until then the safe answer is the
   default, so nothing can become eligible by omission.

4. **The acceptance loop crashed on the first job directory. Fixed in the ticket, not in
   the code.** `2026-08-17__14-04-15` holds only `job.log`, and `ingest_job` raises
   `IngestError` on a missing job `result.json`. Making the function absorb that would
   change an API contract so a shell loop reads more tidily; the loop now skips such
   directories and the PR states that 1 of 22 is an aborted run.

5. **Two agents chained a migration off the same head. Resolved by rebasing 018.**
   `013a1b2c3d4e` and the (uncommitted) `018a1b2c3d4e` both declared
   `down_revision = "010b1c2d3e4f"`, giving two heads and erroring every database-backed
   test at fixture setup. Per the convention in PROGRESS.md's risks section, 018 was
   rebased onto `013a1b2c3d4e` — one line. Three over-long lines in 018's in-flight
   `image_compose.py` and `cli.py` were also wrapped, because `ruff check .` is repo-wide
   and a red lint blocks the gate for everyone. Both edits are formatting or one-line
   plumbing, no behaviour touched; flagged here so 018's owner knows.

6. **The fixtures are real captured output, not synthetic.**
   `services/api/tests/data/harbor_job_complete/` and `harbor_job_partial/` are the JSON
   documents of two real jobs, copied verbatim (the jobs themselves are 3.9 GB of
   transcripts and world trees; only the documents matter to ingest). Chosen over
   synthesising because every existing fixture in that file was written by someone who
   already knew what ingest expects, so it can only confirm a belief agrees with itself —
   and `harbor_job_partial` immediately falsified one, which is how finding 1 surfaced.

7. **One tolerant path had no real instance.** No trial in any of the 22 job directories
   has a `verifier/reward.json` without a `result.json`, so
   `test_a_graded_trial_with_no_result_is_incomplete_and_says_so` builds that state in
   `tmp_path` by removing a real trial's result document. The inputs are real; only their
   combination is arranged, and the test says so.

8. **Reward-row identity churns on every re-ingest. Not fixed.** `_ingest_rewards` deletes
   then re-inserts, so counts are stable (verified: re-running the loop left 61) but every
   row gets a new `reward_id`. Nothing references a reward row today. If anything ever
   does, this becomes a bug; noting it rather than changing a write path this ticket has no
   reason to touch.
