---
okf_summary_path: okf/datasets/apex-adapter.md
---

> **OKF summary:** [`okf/datasets/apex-adapter.md`](../../../okf/datasets/apex-adapter.md)
> This legacy document remains the complete reference until migration is verified.

> **Superseded in part (2026-08-25, principal ruling):** the per-app curation layer described below — `curation/apex-agents.curation.toml`, `CuratedApp`, the `app_*` gates, `AppRecord` emission, and the CLI's exit code 3 — was removed. Harbor's own `dataset.toml` and `task.toml` are the only descriptors honoured; MCP servers travel as bytes inside the task trees. The rest of the plan stands.

# Deterministic Sample and Full APEX Publication Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn a strict Harbor dataset tree into a V1 canonical envelope without inventing a single field, publish the frozen 20-item cross-corpus sample into two independently created databases with byte-identical projections, and publish all 480 `apex-agents` tasks in Harbor `dataset.toml` ordinal order through the merged M2/M3 write path — then make SMB unavailable and prove every materialized byte, every declared Harbor digest, and a stock `harbor` run come back from GCS alone.

**Architecture:** One new production module, `harbor_dataset_curate`, sits *before* the merged importer and produces exactly the artifact the importer already consumes: a directory holding `harbor-dataset-manifest.v1.json`, an `objects/sha256/aa/bb/<hex>` inventory, and the strict Harbor task and component trees. Nothing downstream changes — `ge-ingest dataset --expected-digest` reads that envelope with the same `LocalManifestReader`, uploads through the same receipt-verified `upload` phase, and publishes in the same single transaction. The curator's one structural idea is that the envelope's task trees are **hardlinks into its own object store**, so a 169.50 GB logical corpus occupies about 12 GB of local disk and every shared world byte exists once before anything is uploaded. That is the same move CLAUDE.md standing intuition #1 records: the duplication is removed by the storage tier, not by buying disk. Curation fields the corpus does not declare come from a checked-in per-dataset TOML file that a human wrote and a reviewer can read; a field that is neither observed nor curated is a refusal, never a default.

**Tech Stack:** Python 3.12, asyncio, Pydantic v2, `rfc8785` canonical JSON, SQLAlchemy 2 async ORM, PostgreSQL deferred constraint triggers, Alembic, `ObjectStorage` (`LocalFileStorage`/native `GcsStorage`), pytest, argparse CLI, stock `harbor` for validation only.

---

## Scope and non-negotiable constraints

- Base the work on exact clean commit `dd839dd` (`origin/main`, which includes merged M2 at `50a515e` and merged M3 at PR 73) and migration head `116b1c2d3e4f`. Verify both before the first edit; any drift is `BASE_STALE` and returns this milestone to `DRAFT`.
- **SMB is transfer-only** (principal ruling, 2026-08-25). The corpus at `/Volumes/datasets/harbor-datasets/` is read exactly once, by the curator in Task 5. After the upload in Task 6, GCS is the sole byte source and every materialization, digest assertion, and `harbor` run in Tasks 7-10 must succeed with the mount unavailable. A proof that quietly re-reads `/Volumes` proves nothing.
- **Do not copy the corpus.** The curator reads SMB and writes objects; it never `cp -r`s a task tree. Nothing in this plan writes to `/Volumes/datasets`, which is read-only and is the principal's only copy.
- **Refuse rather than synthesize.** The corpus declares exactly four MCP fields — `name`, `transport`, `command`, `args` — across all 4,376 declarations in 480 tasks (measured, §"Measured corpus facts"). Every other `AppDefinition` field comes from the checked-in curation file or the app is not curated at all. There is no default `install_lines`, no derived `source_commit`, no inferred `is_destructive`, and no computed `seed_data_digest`. M1 already refuses an incomplete proposal and M3 already routes an unknown slug to `unsupported_app_definition`; the curator's job is to hand them a complete proposal or none.
- **The declared source SHA is used as-is** (M3 ruling 3). The curator does not resolve, verify, or fetch a commit. `environment/mcps/*` carries no `.git` and no `.source.json`, so there is nothing to resolve against; the curator records what the curation file declares and the provenance record says so.
- **Destructive-tool review stays manual** (M3 ruling 3). `tools[].is_destructive` in the curation file is a human's reviewed judgement. No heuristic sets it. Task 3 adds a check that fails when a curated app declares tools and the curation file has no `reviewed_by`/`reviewed_at` for them — the gate is on the review having happened, not on its verdict.
- **Shared state-dump values are repeated per app** (M3 ruling 3). V1 is not reopened to add a shared block.
- **An empty `tools` array is accepted** (principal ruling, 2026-08-25, carried from M3). Nine of the eleven APEX MCP servers are curated with tools; a resources-only server with `tools = []` is complete, not incomplete.
- **The strict Harbor tree is immutable input.** No `bundle_path`, `task.toml` byte, `docker_image`, `[[environment.mcp_servers]]` entry, `[verifier]` mode, artifact path, healthcheck, timeout, resource limit, or ordinal is rewritten. No `gs://`, `s3://`, `https://`, or signed URL appears in any task file, database row, or manifest field. Task 9 greps for exactly that.
- **No paid agents or judges.** Every `harbor` invocation uses the nop or oracle agent. `[verifier.env]` in APEX carries `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `CODEX_*`, and `REWARDKIT_*`; all stay unset and the plan claims validation and materialization only, never a graded score. A step that needs a paid credential is marked, skipped, and reported (CLAUDE.md standing intuition #7).
- **No destructive cleanup.** No `dropdb`, `DELETE`, `TRUNCATE`, `gsutil rm`, or removal of a staged envelope. Databases, GCS objects, and the local envelope are immutable evidence.
- Keep human-authored production additions at or below **2,300** lines; **2,500** is a hard stop (M3 ruling 4, restated by the principal for M4). Tests, the curation TOML files, and any generated migration are measured separately. The curation files are data, not code, and are deliberately outside the measured paths — Task 9 states their size explicitly so that exemption is visible rather than convenient.
- Use a unique database name for every implementation, review, and acceptance run (CLAUDE.md rule 10).

## Measured corpus facts this plan is built on

Measured against `/Volumes/datasets/harbor-datasets/apex-agents` on 2026-08-25 before any code was written. Each number is used somewhere below; each is re-measured for the record in Task 6 rather than trusted.

| fact | value | how it was measured |
|---|---:|---|
| task directories | 480 | `find tasks -maxdepth 1 -mindepth 1 -type d \| wc -l` |
| `[[tasks]]` entries in `tasks/dataset.toml` | 480 | `grep -c '^\[\[tasks\]\]'` |
| distinct worlds | 33 | `grep -h '^apex_world_id' tasks/*/task.toml \| sort -u \| wc -l` |
| total logical bytes | **169.50 GB** (169,497,556,...) | Σ over 33 worlds of (task count × one representative task's byte sum) |
| total files | 85,218 | same join, on file counts |
| unique-byte floor | ~11.8 GB | Σ over 33 worlds of one representative task's byte sum |
| dedup ratio | **~14.3x** | 169.50 / 11.84 |
| largest task | 2,117,269,053 B (`world-221-hy-05`) | `stat -f %z` sum |
| median task | ~217 MB (`w127-ah-task-3`, 217,707,736 B) | strided 48-task sample |
| smallest task | 15,738,948 B (`world425-amk-01`) | per-world representative sweep |
| MCP declarations | 4,376 | `awk` over all 480 `task.toml` |
| distinct MCP field keys | **exactly 4**: `name`, `transport`, `command`, `args` | same `awk`, `sort -u` |
| distinct MCP server names | **11** | `sort \| uniq -c` |
| distinct per-task MCP subsets | **exactly 2**: 452 tasks × 9 servers, 28 tasks × 11 | `sort \| uniq -c` on the joined name list |
| agent image | one, `apex-agents-env:0.2.0`, all 480 | `grep -h '^docker_image'` |
| grader image | built per task from `tests/Dockerfile`, `environment_mode = "separate"` | `task.toml` |
| hardlinked files under `tasks/` | **0** | `find tasks -type f -links +1 \| wc -l` |

Two of these deserve their own line because the plan turns on them.

**The 169.50 GB figure has three independent confirmations.** The world-weighted join above; the inventory's recorded "169 GB, rank 1/36" for this bundle; and the merged CLI's own `--no-layers` help text, written during an earlier measured run, which says "169.5 GB of logical content in 11.32 GB of store". Three methods sharing no code agree (CLAUDE.md standing intuition #2). The unique-byte floor derived here, 11.84 GB, is slightly above the 11.32 GB that run recorded — expected, because the per-world representative counts each world's shared bytes once but does not dedup across worlds or across per-task overlays. Task 6 measures the real number; the prediction exists so a wrong one is visible.

**`find -type f -links +1` returns zero.** The README says task `environment/` uploads are hardlinked into `world/`, and the sizes prove the sharing is real — `cw134-aditi-01` and `cw134-aditi-03` are both exactly 25,436,593 bytes over 108 files, `law-world-423-dm-03/04/05` are all exactly 161,411,996 bytes over 194 files. But this SMB export does not present link counts above 1. **The curator must therefore deduplicate by content digest and must not look at `st_nlink` at all.** A hardlink-detecting implementation would silently upload 169.50 GB. Task 4 has a test that pins this.

## What the corpus declares, and what the curator must supply

This table is the whole unknown-app question for APEX, answered from the bytes rather than from the general inventory. It drives the curation file's schema and Task 3's completeness tests.

| `AppDefinition` field | in the corpus? | source |
|---|---|---|
| `name` | **yes** | `[[environment.mcp_servers]].name` (11 distinct) |
| `transport` | **yes** | `[[environment.mcp_servers]].transport` — `stdio` for all 4,376 |
| `command` | **yes** | `/usr/local/bin/apex-mcp` for all 4,376 |
| `args` | **yes** | `[server_name]` for all 4,376 |
| `url` | n/a | no URL server in this dataset; `null` is the observed truth, not a default |
| `image_ref` | **yes** | `[environment].docker_image = "apex-agents-env:0.2.0"` |
| component tree (`path`, `digest`, `layer_manifest_digest`, `resources`) | **yes** | `environment/mcps/<tree>/`, one per server, mapped by the `mcp_servers/<server_name>` subdirectory each tree contains |
| `is_stateful` | **partly — declared indirectly** | `environment/runtime/apex-mcp` exports `HAS_STATE=true` for `chat_server` and `STATE_LOCATION` for `chat_server`, `edgar_sec`, `fmp_server`. The curation file declares it; Task 3 cross-checks the declaration against `apex-mcp` and refuses a contradiction. |
| `state_dump_command`, `state_dump_path` | **no** | curation file. The corpus seeds state into `/.apps_data/` and never reads it back out; the inventory calls this the important gap. Repeated per app (M3 ruling 3). |
| `seed_data_digest` | **no** | curation file, or `null`. Seed bytes are real (`tasks/*/environment/.apps_data/`) and nothing digests them. If the curation file declares one it must appear in the manifest object inventory or M3's completeness gate refuses. |
| `install_lines` | **no** | curation file. Servers are baked into `apex-agents-env:0.2.0`; nothing anywhere records install lines. |
| `source_repo_url`, `source_commit` | **no** | curation file, **used as-is** (M3 ruling 3). No `.git` and no `.source.json` exists under `environment/mcps/*`. |
| `license_expression` | **no** (per app) | curation file. The dataset is CC-BY-4.0; the servers' own licensing is not declared per server. |
| `tools[]`, `tools[].is_destructive` | **no** | curation file, manually reviewed (M3 ruling 3). No tool manifest exists; `scripts/extract_tools.py` is a build-time helper whose output is not checked in. |
| `credentials[]` | **partly** | `edgar_sec/.env.example` (`EDGAR_USER_AGENT`) and `fmp/.env.example` (`FMP_API_KEY`, `FMP_DATABASE_URL`, `FMP_OFFLINE_MODE`, `FMP_LOG_LEVEL`) are the only two of eleven trees with any credential surface. The other nine declare none, which is an observed fact, not an omission. **Credential values have no field anywhere** and the curation file's parser rejects a `value`/`secret`/`token` key. |

The server-name-to-source-tree mapping is derivable and therefore **verified, not declared**: every tree contains exactly one `mcp_servers/<server_name>` directory matching a declared name, except `fmp`, which contains `fmp_server` and an undeclared `auth_server`. The curation file states the mapping and Task 3 fails when a stated mapping does not match a real `mcp_servers/<name>` directory, so the one ambiguous case is resolved by a human and checked by the machine.

## The frozen 20-item sample, and its two subsets

The 20 members are frozen identities (proof `116-harbor-dataset-import.md:177-224`) and no member may be silently replaced. **All 20 exist on the mount** — verified 2026-08-25, each dataset present with a `tasks/dataset.toml`, each named task directory present.

The split below is this plan's *proposed* classification. Task 4 re-derives each row from the mount and the inventory and writes the evidence beside it; a row that does not survive re-derivation is amended in the sample file with a reason, never dropped.

| subset | members | why |
|---|---|---|
| `publishable` (12) | `aa-omniscience/1`, `apex-swe/1-aws-s3-snapshots`, `apex-accounting/world-9-task-13`, `gdpval/accountants-and-auditors-43dc9778`, `healthbench/theme-communication-020af6dd`, `apex-swe-observability/0xpolygon-bor-1710`, `genebench-pro/carrier-cnv-pseudogene-residual-risk`, `prbench/finance-accounting-financial-statement-analysis-0d3f1d80`, `apex-agents/128-jr-1`, `rli/3d-animations-for-earbud-product-004`, `scipredict-nbk/68af5550cbf934a01b45c68f`, `financemath/test-0` | inventory status `converted_unvalidated`, and either declares no apps or declares only the curated APEX suite |
| `expected_refusal` (8) | `handbook/finance_meridian_partners_158b9045`, `ale/agriculture-env-crop-rotation-d02`, `enterpriseops/calendar-0349e59e`, `aa-briefcase-lite/w1-t1`, `fortress-adversarial/0003-adv`, `officeqa/uid0001`, `researchrubrics/ai-ml-6a605351`, `mcp-atlas/airtable-alchemy-brave-search-7b5b25a3` | see the code table below |

| member | fixed outcome | code | why, from a recorded fact |
|---|---|---|---|
| `handbook/…` | `unsupported` | `unsupported_app_definition` | inventory status `partially_blocked`; declares one `mcp-proxy` app over `url` transport with no source, no license, no tools. Structurally corroborated on the mount: no `solution/` directory. |
| `ale/…` | curator `conversion_failure` | `unsupported_source_shape` | `partially_blocked`; no `solution/`; declares no apps, so there is no app refusal to assert — the honest outcome is a manifest-recorded conversion failure, not an import refusal |
| `enterpriseops/…` | `unsupported` | `unsupported_app_definition` | `partially_blocked`; no `solution/`; declares `gym-calendar`; inventory §7 records that this mirror has no `.source.json` sha and no `.git`, so `source_commit` is unavailable and a curator may not invent one |
| `mcp-atlas/…` | `unsupported` | `unsupported_app_definition` | `converted_unvalidated` but the `atlas` proxy's upstream repo is unpinned — inventory §12.4 marks it `needs_measurement — pin the upstream repo first`, and §12.2 records only a tool *count* (7-37), never a list, so `tools[].is_destructive` cannot be reviewed |
| `aa-briefcase-lite/…`, `fortress-adversarial/…`, `officeqa/…`, `researchrubrics/…` | curator `conversion_failure` | `unsupported_source_shape` | all four are inventory status `conversion_in_progress`; a conversion that has not finished cannot produce a validated task record, and V1's `ValidationRecord.status` is `Literal["passed"]` with no other value to tell the truth with |

Two distinct honest outcomes are being kept apart on purpose. A member whose *app metadata* is incomplete becomes a member task with an incomplete app proposal and the importer refuses it with a code — that exercises M3's private-app gate at corpus breadth. A member whose *conversion* is incomplete never becomes a member task at all and appears in `conversion_failures[]` — that exercises V1's failure vocabulary. Collapsing them into one bucket would let a conversion bug hide behind an app refusal.

## Names fixed once, used everywhere

| kind | name |
|---|---|
| production module | `services/api/src/ge_api/services/harbor_dataset_curate.py` |
| ge-core additions | `ge_core.layer_manifest.tree_entries`, `ge_core.layer_manifest.tree_resources` |
| curator types | `CurationFile`, `CuratedApp`, `CuratedTool`, `CuratedCredential`, `CurationGap`, `CuratedEnvelope`, `CurationMetrics` |
| curator functions | `read_curation_file`, `curate_dataset`, `write_object`, `write_manifest`, `_task_record`, `_app_record`, `_topology_from_task`, `_link_into_envelope`, `curation_gap` |
| CLI | `ge-ingest dataset-curate`, `_run_dataset_curate` |
| curation data | `curation/apex-agents.curation.toml`, `curation/frozen-sample.toml`, `curation/README.md` |
| test support | `services/api/tests/harbor_dataset_curate_support.py`, `write_strict_harbor_tree`, `curation_file_for`, `EnvelopeProjection`, `read_envelope_projection` |
| tests | `test_harbor_dataset_curate.py`, `test_harbor_dataset_curate_cli.py`, `test_harbor_dataset_sample.py`, `test_z_harbor_dataset_apex.py` |
| migration (only if Task 8 measures over budget) | revision `116c1d2e3f40`, down revision `116b1c2d3e4f` |

## File map

### Create

- `services/api/src/ge_api/services/harbor_dataset_curate.py` — the curator: curation-file model, strict-tree walk, digest-keyed object store, hardlinked envelope construction, V1 record emission, metrics.
- `curation/README.md` — what a curation file is, why every field in it is a human's declaration, and the rule that a field which is neither observed nor curated is a refusal.
- `curation/apex-agents.curation.toml` — the eleven APEX MCP servers as unknown-app definitions.
- `curation/frozen-sample.toml` — the 20 frozen members, their subset, and each `expected_refusal` member's fixed code.
- `services/api/tests/harbor_dataset_curate_support.py` — strict-tree fixture writer and envelope projection reader.
- `services/api/tests/test_harbor_dataset_curate.py` — curator unit and determinism coverage.
- `services/api/tests/test_harbor_dataset_curate_cli.py` — `dataset-curate` argument parsing, output, exit codes.
- `services/api/tests/test_harbor_dataset_sample.py` — the 20-item sample split and E2 two-database determinism.
- `services/api/tests/test_z_harbor_dataset_apex.py` — corpus-scale coverage, marked `apex` and deselected by default.

### Modify

- `packages/ge-core/src/ge_core/layer_manifest.py` — add `tree_entries` and `tree_resources`, moved verbatim from `harbor_dataset_test_support._tree_entries`/`_tree_resources`. Their existing docstring already says they produce "the layer entries `LocalManifestReader.snapshot_tree` would produce" — a production algorithm living in a test file. This move removes a duplicate implementation rather than adding one.
- `services/api/tests/harbor_dataset_test_support.py:110-166` — delete `_tree_entries` and `_tree_resources`, import them from `ge_core.layer_manifest`; delete `_sha256`, `_write_object`, `_write_manifest`, import `write_object`/`write_manifest` and the digest helper from `harbor_dataset_curate`. Every existing fixture writer keeps its current behaviour and its current tests.
- `services/api/src/ge_api/cli.py:145-263, 773-833, 1641-1660` — add the `dataset-curate` subparser, `_run_dataset_curate`, and its dispatch arm; change `_MANIFEST_DIGEST_RE.match` to `re.fullmatch` semantics (M3 nitpick 1).
- `services/api/src/ge_api/services/harbor_dataset_publish.py:675-700` — replace the three `assert`s in `_attempt_identity` with a raising check that survives `python -O` (M3 nitpick 2).
- `services/api/tests/test_harbor_dataset_import_cli.py` — a digest string with a trailing newline must be rejected.
- `services/api/tests/test_harbor_dataset_reports.py` — `_attempt_identity`'s invariant failure raises under `-O`.
- `services/api/migrations/versions/20260825_0300_116_task_binding_row_local.py` — **conditional**, created only if Task 8's measurement exceeds the stated bound.
- `services/api/tests/test_migrations.py`, `services/api/tests/test_harbor_dataset_constraints.py` — conditional, alongside that migration.

## Outcome vocabulary

The importer's table is unchanged from M3. The curator has its own, smaller one; it is a build tool and its outcomes are exit codes, not `ImportReport` statuses.

| Condition | `ge-ingest dataset-curate` exit | what is written |
|---|---:|---|
| Every member converts, every declared app is curated and complete | 0 | full envelope; `conversion_failures` may still be non-empty |
| A task declares an MCP server name with no curation entry | 3 | nothing; names the server and the task |
| A curation entry is missing a required field | 3 | nothing; names the app and the exact field (`CurationGap`) |
| A curation entry states a `component_path` with no matching `mcp_servers/<name>` directory | 3 | nothing; names both |
| A curation entry declares tools with no `reviewed_by`/`reviewed_at` | 3 | nothing; names the app |
| A curation entry contains a credential `value`/`secret`/`token` key | 3 | nothing; names the app and the key, and does not echo the value |
| A member task cannot be converted | 0 | member omitted; one `conversion_failures[]` entry with a `FailureCategory` |
| The source tree is unreadable or changes under the walk | 4 | nothing |
| `--expect-manifest-digest` is given and the emitted manifest differs | 5 | envelope written, digest mismatch reported |

## The curator, stated once

`curate_dataset(source_root, curation, out_root)` runs in this exact order. Every step is observable and every step has a named test.

1. **Read `tasks/dataset.toml`.** Its `[[tasks]]` order is the ordinal order, full stop. Ordinals are assigned `0..n-1` by position in that file, never by sorting names. Its declared `digest` per task is the value asserted against `harbor_content_digest` of the materialized tree in Task 7 — declared and computed are compared, and a mismatch is a conversion failure, not a rewrite.
2. **Walk each task directory once, descriptor-relative, no-follow.** For every regular file: compute `sha256`, and if that digest is not already in the envelope's object store, stream the bytes into `out_root/objects/sha256/aa/bb/<hex>`. Then `os.link` that object into `out_root/<bundle_path>/<relative path>` and `os.chmod` the link's target only on first write. Directories are created; symlinks and non-regular entries are a refusal (`LocalManifestReader` refuses them later anyway, and finding out at curation time is cheaper).
   - Deduplication is **by digest only**. `st_nlink` is never read. This is the measured-fact rule above.
   - The hardlink is what makes the envelope fit: 85,218 logical files reduce to roughly 6,000-15,000 objects, and the envelope's real disk usage is the unique bytes plus inodes, while `LocalManifestReader` walking `bundle_path` still sees a complete, ordinary Harbor tree of regular files.
3. **Emit one `LayerEntry` list per task** via `ge_core.layer_manifest.tree_entries`, encode it with `encode_layer_manifest`, store the encoded bytes as an object, and record that object's digest as the task's `bundle_manifest_digest`. `tree_resources` gives `TaskResources`.
4. **Project topology from `task.toml` bytes**, not from a guess: `step_count` is 1 (no `task.toml` in the whole corpus declares a `steps` array — the inventory measured 0 of 21,548), `verifier_environment_mode` from `[verifier].environment_mode` defaulting to Harbor's own `shared`, `environment_type` from the presence of `[environment].docker_image`, `criterion_count` and `dimensions` from `tests/*/rubric.toml`.
5. **Bind apps.** A task's `app_identities` is the sorted list of curated identities for the MCP server names that task declares. The 452/28 split means exactly two distinct lists appear across APEX, and Task 8 asserts both survive the round trip. A declared server with no curation entry is exit 3 — the curator refuses the whole dataset rather than emitting a task bound to nothing.
6. **Emit component trees.** Each curated app's `environment/mcps/<tree>` is walked and stored exactly like a task tree, producing `AppComponent.path`, `.digest` (via the existing `directory_digest`), `.layer_manifest_digest`, and `.resources`.
7. **Emit the manifest.** `rfc8785.dumps(document) + b"\n"`, byte-identical to what `_write_manifest` in the test support already produces, because it *is* that function, moved. `objects[]` is sorted by digest; `tasks[]` is in ordinal order; `apps[]` is sorted by identity; `conversion_failures[]` is sorted by `source_task_id`.

**Determinism is a property of this ordering, and Task 4 proves it by running the curator twice into two output roots and comparing manifest bytes.** The three places non-determinism could enter are dictionary iteration (every emitted list is explicitly sorted or explicitly ordinal), filesystem walk order (`tree_entries` sorts by relative path), and timestamps (the provenance record carries the curation file's declared values and the source revision, never `datetime.now()`).

## Where the SMB read happens, and where it stops

| task | reads `/Volumes` | reads GCS | why |
|---|---|---|---|
| 1-4 | no | no | unit work on generated strict trees |
| 5 | **yes, once** | no | the single curation pass over the corpus |
| 6 | no | writes | upload the envelope from local disk |
| 7-10 | **no — and proven** | yes | source-offline materialization, digest assertion, `harbor` runs, second-database compare |

Task 7 establishes the offline claim two ways that share no mechanism, because the obvious ways to establish it are all bad. Unmounting is destructive and needs the principal's only copy back afterwards; renaming the mount point is the same thing wearing a different name; `LD_PRELOAD` interposition is not portable to macOS with SIP and is not a proof anybody can re-run. The two methods used instead are:

1. **A storage call log.** `RecordingStorage` (already in the test support) records every `ObjectStorage` call. Materialization runs with a `GcsStorage` wrapped in it, and the assertion is that the set of digests materialized equals the set of digests the manifest declares, every one arriving through a `GcsStorage` call. No local filesystem read of the corpus can produce a digest that never appeared in a storage call, because the materializer has no other source.
2. **An `opensnoop` capture over the materializing process.** `sudo opensnoop -n <pid>` (or `fs_usage -w -f filesys`) for the duration of the run, filtered to `/Volumes/datasets`, must produce zero lines. This is a direct observation of the syscall, not an inference about the code.

Both must pass. Method 1 proves the bytes came from GCS; method 2 proves nothing else was opened. If `opensnoop` is unavailable without a credential or an SIP change the run is **marked and reported**, method 1 stands alone, and the proof packet says so — it does not silently drop to one method.

## Required unique-database preamble

Before the first PostgreSQL-backed pytest command in each fresh task shell, run this exact function and call it with that task number (for example, `p116_use_unique_db 4`). Reuse that database only within the current task; a later task or rerun calls the function again and receives a new name.

```bash
set -o pipefail
p116_use_unique_db() {
  local task_number="$1"
  export P116_TASK_DB="ge_test_p116_m4_t${task_number}_$(date +%Y%m%d%H%M%S)_$$"
  createdb -h localhost -U ge "$P116_TASK_DB"
  export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_TASK_DB"
}
```

Expected: `createdb` exits 0 and `GE_API_TEST_DATABASE_URL` names a database that did not exist before this task. Keep it as evidence; never destructively reset or clean it.

---

### Task 1: Move the envelope writer into production and confirm nothing downstream moved

**Files:**
- Modify: `packages/ge-core/src/ge_core/layer_manifest.py`
- Create: `services/api/src/ge_api/services/harbor_dataset_curate.py`
- Modify: `services/api/tests/harbor_dataset_test_support.py`
- Create: `services/api/tests/test_harbor_dataset_curate.py`

- [ ] **Step 1: Write the failing move tests**

Create `services/api/tests/test_harbor_dataset_curate.py`:

```python
"""The envelope writer is production code that tests call, not test code.

`_tree_entries` in the test support carried the docstring "the layer entries
`LocalManifestReader.snapshot_tree` would produce" -- a second implementation
of a production algorithm, living where no production caller could reach it.
The curator needs exactly that algorithm, so it moves rather than doubles.
"""

from pathlib import Path

import pytest

from ge_api.services.harbor_dataset_curate import (
    digest_bytes,
    write_manifest,
    write_object,
)
from ge_core.layer_manifest import tree_entries, tree_resources


def test_tree_entries_is_importable_from_ge_core() -> None:
    assert callable(tree_entries)
    assert callable(tree_resources)


def test_test_support_no_longer_defines_its_own_tree_walk() -> None:
    import services.api.tests.harbor_dataset_test_support as support  # noqa: PLC0415

    assert not hasattr(support, "_tree_entries")
    assert not hasattr(support, "_tree_resources")
    assert not hasattr(support, "_write_object")
    assert not hasattr(support, "_write_manifest")


def test_tree_entries_normalises_mode_by_the_execute_bit_alone(tmp_path: Path) -> None:
    (tmp_path / "plain.txt").write_bytes(b"plain\n")
    script = tmp_path / "run.sh"
    script.write_bytes(b"#!/bin/sh\n")
    script.chmod(0o700)

    modes = {entry.path: entry.mode for entry in tree_entries(tmp_path)}

    assert modes["plain.txt"] == 0o644
    assert modes["run.sh"] == 0o755


def test_tree_entries_is_sorted_by_relative_path(tmp_path: Path) -> None:
    for name in ("z.txt", "a.txt", "m/inner.txt"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(name.encode())

    paths = [entry.path for entry in tree_entries(tmp_path)]

    assert paths == sorted(paths)


def test_write_object_uses_the_reader_s_two_level_fanout(tmp_path: Path) -> None:
    digest = write_object(tmp_path, b"payload\n")
    hexdigest = digest.removeprefix("sha256:")

    stored = tmp_path / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest

    assert digest == digest_bytes(b"payload\n")
    assert stored.read_bytes() == b"payload\n"


def test_write_object_is_idempotent_for_repeated_bytes(tmp_path: Path) -> None:
    first = write_object(tmp_path, b"same\n")
    second = write_object(tmp_path, b"same\n")

    assert first == second
    stored = list((tmp_path / "objects").rglob("*"))
    assert len([item for item in stored if item.is_file()]) == 1


def test_write_manifest_emits_canonical_json_with_a_trailing_newline(
    tmp_path: Path,
) -> None:
    digest = write_manifest(tmp_path, {"b": 1, "a": 2})

    raw = (tmp_path / "harbor-dataset-manifest.v1.json").read_bytes()

    assert raw == b'{"a":2,"b":1}\n'
    assert digest == digest_bytes(raw)
```

```bash
set -o pipefail
cd /Users/djb/Projects/general-environments/.worktrees/devin-p1-116-m4
uv run pytest services/api/tests/test_harbor_dataset_curate.py -x -q 2>&1 | tail -20
```

Expected RED: `ModuleNotFoundError: No module named 'ge_api.services.harbor_dataset_curate'`.

- [ ] **Step 2: Move `tree_entries`/`tree_resources` into `ge_core.layer_manifest`**

Move the two functions verbatim from `harbor_dataset_test_support.py:123-155`, renamed without the leading underscore and with `root: Path` typed as the public parameter. Keep the docstring; it is the reason for the move. Do not change the mode-normalisation rule, the sort key, or the directory handling — anything that changes here changes every existing M1/M2/M3 fixture's digests and the whole merged suite goes red for the wrong reason.

- [ ] **Step 3: Create `harbor_dataset_curate.py` with the writer half only**

Define `digest_bytes`, `write_object`, and `write_manifest`, moved from the test support. `write_object` streams rather than taking `bytes` for the file path variant added in Task 2; the `bytes` overload here is what the manifest and layer-manifest writers use.

- [ ] **Step 4: Repoint the test support and prove the merged suite is unmoved**

```bash
set -o pipefail
p116_use_unique_db 1
uv run pytest services/api/tests/test_harbor_dataset_curate.py -q 2>&1 | tail -10
uv run pytest services/api/tests/test_harbor_dataset_import.py \
  services/api/tests/test_harbor_dataset_apps.py \
  services/api/tests/test_harbor_dataset_reports.py \
  services/api/tests/test_harbor_dataset_import_cli.py -q 2>&1 | tail -15
```

Expected GREEN: the new file passes, and every merged M1/M2/M3 test passes unchanged. **If any merged test's expected manifest digest changed, the move was not verbatim — revert and redo it, do not update the expectation.** That expectation is a pinned receipt from a real acceptance run.

- [ ] **Step 5: Commit**

```bash
git add packages/ge-core/src/ge_core/layer_manifest.py \
  services/api/src/ge_api/services/harbor_dataset_curate.py \
  services/api/tests/harbor_dataset_test_support.py \
  services/api/tests/test_harbor_dataset_curate.py
git commit -m "refactor(core): move the canonical envelope writer into production"
```

---

### Task 2: Build the strict-tree walk with digest-keyed hardlinked objects

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_curate.py`
- Create: `services/api/tests/harbor_dataset_curate_support.py`
- Modify: `services/api/tests/test_harbor_dataset_curate.py`

- [ ] **Step 1: Write the failing walk tests**

Add to `harbor_dataset_curate_support.py` a `write_strict_harbor_tree(root, *, tasks, shared_payload)` that builds a miniature Harbor dataset — a `tasks/dataset.toml` with `[[tasks]]` entries in a stated order, per-task `task.toml`/`instruction.md`/`tests/`/`environment/`, and a `shared_payload` written byte-identically into several tasks' `environment/` so the dedup path has something real to collapse. Then add to `test_harbor_dataset_curate.py`:

```python
def test_shared_bytes_are_stored_once_and_hardlinked_into_every_task(
    tmp_path: Path,
) -> None:
    """The 169.50 GB / 11.8 GB fact, at fixture scale.

    Three tasks carry the same world payload. One object exists. Each task
    tree still presents an ordinary regular file, because the envelope links
    rather than copies -- which is the only reason a 169 GB corpus fits in
    12 GB of local disk before upload.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source, tasks=("alpha", "beta", "gamma"), shared_payload=b"world bytes\n"
    )

    envelope = curate_dataset(source, curation_file_for(()), out)

    payload_digest = digest_bytes(b"world bytes\n")
    hexdigest = payload_digest.removeprefix("sha256:")
    stored = out / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest
    assert stored.is_file()

    for name in ("alpha", "beta", "gamma"):
        linked = out / f"tasks/{name}/environment/world.bin"
        assert linked.is_file()
        assert not linked.is_symlink()
        assert linked.read_bytes() == b"world bytes\n"
        assert linked.stat().st_ino == stored.stat().st_ino

    assert envelope.metrics.object_count < envelope.metrics.file_count
    assert envelope.metrics.logical_bytes > envelope.metrics.unique_bytes


def test_deduplication_never_consults_the_link_count(tmp_path: Path) -> None:
    """`find -type f -links +1` returns 0 on the real SMB export.

    The corpus README says world bytes are hardlinked and the byte totals
    prove the sharing is real, but this mount does not present st_nlink > 1.
    An implementation that deduplicated on link count would upload 169.50 GB
    and report success. Content digest is the only key.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source, tasks=("alpha", "beta"), shared_payload=b"identical\n"
    )
    for name in ("alpha", "beta"):
        assert (source / f"tasks/{name}/environment/world.bin").stat().st_nlink == 1

    envelope = curate_dataset(source, curation_file_for(()), out)

    assert envelope.metrics.unique_bytes < envelope.metrics.logical_bytes


def test_ordinals_follow_dataset_toml_order_not_lexical_order(tmp_path: Path) -> None:
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha", "mike"), shared_payload=b"w\n"
    )

    envelope = curate_dataset(source, curation_file_for(()), out)
    names = [task.harbor_name for task in envelope.manifest.tasks]
    ordinals = [task.ordinal for task in envelope.manifest.tasks]

    assert [name.rsplit("/", 1)[-1] for name in names] == ["zulu", "alpha", "mike"]
    assert ordinals == [0, 1, 2]


def test_a_symlink_in_the_source_tree_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    (source / "tasks/alpha/environment/link").symlink_to("world.bin")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), out)

    assert "tasks/alpha/environment/link" in str(caught.value)


def test_the_emitted_tree_is_what_the_reader_expects(tmp_path: Path) -> None:
    """The envelope is only useful if the merged M1 reader can read it."""
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    envelope = curate_dataset(source, curation_file_for(()), out)

    reader = LocalManifestReader()
    root_fd = reader.open_root(out)
    try:
        raw = reader.read_manifest(
            root_fd, PurePosixPath("harbor-dataset-manifest.v1.json"), ImportLimits()
        )
    finally:
        os.close(root_fd)

    assert digest_bytes(raw) == envelope.manifest_digest
```

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_curate.py -x -q 2>&1 | tail -20
```

Expected RED: `ImportError: cannot import name 'curate_dataset'`.

- [ ] **Step 2: Implement the walk**

Implement `curate_dataset` steps 1-3 of "The curator, stated once": read `tasks/dataset.toml` for order, walk each task descriptor-relative with `os.scandir` and `O_NOFOLLOW`, digest each regular file with a 1 MiB chunk reader, `write_object` on first sight of a digest, `os.link` into the envelope path, emit `tree_entries`/`tree_resources` and the layer manifest object. Raise `CurationRefused` on a symlink, a non-regular entry, or a file whose digest changes between the hash pass and the link pass.

Accumulate `CurationMetrics`: `file_count`, `object_count`, `logical_bytes`, `unique_bytes`, `dedup_ratio`, `largest_file_bytes`, `walk_seconds`.

One implementation note that is load-bearing: `os.link` across filesystems fails with `EXDEV`. The envelope root and its object store are the same directory tree by construction, so this cannot happen — but catch `OSError` and re-raise as `CurationRefused` naming both paths, because the failure mode if someone later splits them is a silent 169 GB copy.

- [ ] **Step 3: GREEN and commit**

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_curate.py -q 2>&1 | tail -10
```

Expected: all pass.

```bash
git add services/api/src/ge_api/services/harbor_dataset_curate.py \
  services/api/tests/harbor_dataset_curate_support.py \
  services/api/tests/test_harbor_dataset_curate.py
git commit -m "feat(api): walk a strict Harbor tree into a digest-keyed envelope"
```

---

### Task 3: Curation files — the fields the corpus does not declare

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_curate.py`
- Create: `curation/README.md`, `curation/apex-agents.curation.toml`
- Modify: `services/api/tests/test_harbor_dataset_curate.py`

- [ ] **Step 1: Write the failing curation tests**

```python
def test_a_declared_server_with_no_curation_entry_refuses_the_dataset(
    tmp_path: Path,
) -> None:
    """Refuse rather than synthesize.

    The corpus declares four MCP fields and nothing else. An app the curator
    was not told about cannot be completed from what is on disk, and emitting
    a task bound to a half-app would hand the importer a proposal M3's gate
    would refuse anyway -- one milestone later, with a worse diagnostic.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    assert "calendar_server" in str(caught.value)
    assert "alpha" in str(caught.value)


@pytest.mark.parametrize(
    "missing_field",
    [
        "source_repo_url",
        "source_commit",
        "license_expression",
        "install_lines",
    ],
)
def test_an_incomplete_curation_entry_names_the_exact_missing_field(
    tmp_path: Path, missing_field: str
) -> None:
    curation = curation_file_for(("calendar_server",), omit=missing_field)

    gap = curation_gap(curation.apps["calendar_server"])

    assert gap is not None
    assert gap.field == missing_field


def test_an_empty_tools_list_is_complete() -> None:
    """Principal ruling, carried from M3.

    A resources-only MCP server has a reviewable surface of zero, not an
    unreviewable one. V1's closed AppDefinition already requires the key to
    be present, so "no tools" is a stated fact.
    """
    curation = curation_file_for(("calendar_server",), tools=())

    assert curation_gap(curation.apps["calendar_server"]) is None


def test_declared_tools_without_a_recorded_manual_review_are_refused() -> None:
    """M3 ruling 3: destructive-tool review stays manual even while private.

    Nothing in this corpus marks any tool destructive, and no heuristic here
    may. The gate is on a human having reviewed, not on the verdict.
    """
    curation = curation_file_for(
        ("filesystem_server",), tools=("delete_file",), reviewed_by=None
    )

    gap = curation_gap(curation.apps["filesystem_server"])

    assert gap is not None
    assert gap.field == "tools_reviewed_by"


def test_a_credential_value_key_is_refused_without_echoing_the_value(
    tmp_path: Path,
) -> None:
    raw = """
    [apps.fmp_server]
    component_path = "environment/mcps/fmp"
    [[apps.fmp_server.credentials]]
    env_var = "FMP_API_KEY"
    description = "Financial Modeling Prep key"
    required = false
    third_party_api = true
    value = "sk-live-do-not-store-this"
    """
    path = tmp_path / "bad.curation.toml"
    path.write_text(raw)

    with pytest.raises(CurationRefused) as caught:
        read_curation_file(path)

    message = str(caught.value)
    assert "value" in message
    assert "sk-live-do-not-store-this" not in message


def test_a_component_path_without_a_matching_server_directory_is_refused(
    tmp_path: Path,
) -> None:
    """The one mapping the corpus can check, it checks.

    Every mcps/<tree> holds exactly one mcp_servers/<server_name> directory
    matching a declared name -- except fmp, which also holds an undeclared
    auth_server. So a human states the mapping and the machine verifies it,
    which is what makes the ambiguous case safe.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )
    curation = curation_file_for(
        ("calendar_server",), component_path="environment/mcps/nowhere"
    )

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation, tmp_path / "envelope")

    assert "environment/mcps/nowhere" in str(caught.value)


def test_a_stateful_declaration_contradicting_the_runtime_shim_is_refused(
    tmp_path: Path,
) -> None:
    """`environment/runtime/apex-mcp` exports HAS_STATE/STATE_LOCATION.

    is_stateful is not declared in task.toml, but it is not free-form either.
    Where the corpus says something, a curation file that says the opposite
    is a mistake worth catching at curation time.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        servers=("chat_server",),
        runtime_state_locations={"chat_server": "/.apps_data/chat"},
    )
    curation = curation_file_for(("chat_server",), is_stateful=False)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation, tmp_path / "envelope")

    assert "chat_server" in str(caught.value)
    assert "is_stateful" in str(caught.value)
```

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_curate.py -x -q 2>&1 | tail -20
```

Expected RED: `ImportError: cannot import name 'read_curation_file'`.

- [ ] **Step 2: Implement `CurationFile`, `CuratedApp`, `curation_gap`, and the cross-checks**

`read_curation_file` parses with `tomllib` into closed Pydantic models — `extra="forbid"` is what makes the credential-value test pass, and the error handler must format the offending *key* without the value. `curation_gap` returns the first missing required field in a fixed order so the diagnostic is deterministic. The `component_path` and `is_stateful` cross-checks run inside `curate_dataset` where the source tree is available.

- [ ] **Step 3: Write `curation/apex-agents.curation.toml` and `curation/README.md`**

One `[apps.<server_name>]` block per declared server name, eleven in total. Each carries `identity`, `slug`, `version`, `component_path`, `source_repo_url`, `source_commit`, `license_expression`, `install_lines`, `is_stateful`, `state_dump_command`, `state_dump_path`, `seed_data_digest`, `tools` with `is_destructive`, `credentials`, `reviewed_by`, `reviewed_at`.

Fill from what is observable and from the reviewer's judgement, and **leave a field empty rather than guessing** — an empty required field makes the curator exit 3 with that field's name, which is the correct state for an app nobody has actually reviewed yet.

Facts to carry across from the measurement, so the file does not restate them wrongly:

- `component_path` for the eleven: `calendar_server`→`environment/mcps/calendar`, `chat_server`→`chat`, `code_execution_server`→`code`, `docs_server`→`documents`, `edgar_sec`→`edgar_sec`, `filesystem_server`→`filesystem`, `fmp_server`→`fmp`, `mail_server`→`mail`, `pdf_server`→`pdfs`, `sheets_server`→`spreadsheets`, `slides_server`→`presentations`.
- `is_stateful = true` for `chat_server`, `edgar_sec`, `fmp_server` (the three the runtime shim gives a `STATE_LOCATION`); false for the other eight.
- `credentials` for `edgar_sec` (`EDGAR_USER_AGENT`, `third_party_api = true`) and `fmp_server` (`FMP_API_KEY`, `third_party_api = true`; `FMP_DATABASE_URL`, `FMP_OFFLINE_MODE`, `FMP_LOG_LEVEL`, `third_party_api = false`). Empty for the other nine — an observed fact.
- `state_dump_command`/`state_dump_path` repeated per stateful app (M3 ruling 3).

`curation/README.md` states the refuse-rather-than-synthesize rule, the manual destructive review rule, and that `source_commit` is used as-is with no resolution.

- [ ] **Step 4: GREEN and commit**

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_curate.py -q 2>&1 | tail -10
uv run ruff format .
```

```bash
git add services/api/src/ge_api/services/harbor_dataset_curate.py \
  services/api/tests/test_harbor_dataset_curate.py \
  curation/README.md curation/apex-agents.curation.toml
git commit -m "feat(api): curate unknown-app definitions from a reviewed file"
```

---

### Task 4: Determinism, conversion failures, and the `dataset-curate` CLI

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_curate.py`, `services/api/src/ge_api/cli.py`
- Create: `services/api/tests/test_harbor_dataset_curate_cli.py`
- Modify: `services/api/tests/test_harbor_dataset_curate.py`

- [ ] **Step 1: Write the failing determinism and failure-category tests**

```python
def test_two_runs_over_the_same_tree_emit_byte_identical_manifests(
    tmp_path: Path,
) -> None:
    """116-E2's precondition.

    Two independently created databases can only be compared byte-for-byte
    if the manifest they were built from is itself byte-stable. Sorted lists,
    ordinal task order, and a provenance record with no wall clock in it are
    the three reasons this holds; this test is what notices when one of them
    stops holding.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha", "mike"), shared_payload=b"w\n"
    )

    first = curate_dataset(source, curation_file_for(()), tmp_path / "first")
    second = curate_dataset(source, curation_file_for(()), tmp_path / "second")

    first_raw = (tmp_path / "first/harbor-dataset-manifest.v1.json").read_bytes()
    second_raw = (tmp_path / "second/harbor-dataset-manifest.v1.json").read_bytes()

    assert first_raw == second_raw
    assert first.manifest_digest == second.manifest_digest


def test_two_runs_emit_the_same_object_inventory(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("a", "b"), shared_payload=b"w\n")

    curate_dataset(source, curation_file_for(()), tmp_path / "first")
    curate_dataset(source, curation_file_for(()), tmp_path / "second")

    def inventory(root: Path) -> set[str]:
        objects = root / "objects"
        return {
            item.relative_to(objects).as_posix()
            for item in objects.rglob("*")
            if item.is_file()
        }

    assert inventory(tmp_path / "first") == inventory(tmp_path / "second")


def test_an_unconvertible_member_becomes_a_conversion_failure_not_a_member(
    tmp_path: Path,
) -> None:
    """Two honest outcomes, kept apart.

    A member whose *app metadata* is incomplete stays a member and the
    importer refuses it with a code. A member whose *conversion* never
    finished is not a member at all. Collapsing these lets a conversion bug
    hide behind an app refusal.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("good", "broken"), shared_payload=b"w\n")
    (source / "tasks/broken/instruction.md").unlink()

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    names = [task.harbor_name.rsplit("/", 1)[-1] for task in envelope.manifest.tasks]
    failures = {
        failure.source_task_id: failure.category
        for failure in envelope.manifest.conversion_failures
    }

    assert names == ["good"]
    assert failures == {"broken": "missing_instruction_or_criteria"}


def test_conversion_failures_are_sorted_by_source_task_id(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("zed", "abe", "mid"), shared_payload=b"w\n")
    for name in ("zed", "abe", "mid"):
        (source / f"tasks/{name}/instruction.md").unlink()

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")
    ids = [failure.source_task_id for failure in envelope.manifest.conversion_failures]

    assert ids == sorted(ids)


def test_declared_dataset_toml_digest_mismatch_is_a_conversion_failure(
    tmp_path: Path,
) -> None:
    """Declared and computed are compared; neither is rewritten."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    toml = source / "tasks/dataset.toml"
    toml.write_text(toml.read_text().replace("sha256:", "sha256:00", 1))

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    assert envelope.manifest.tasks == []
    assert [f.category for f in envelope.manifest.conversion_failures] == [
        "identity_collision_or_unstable_digest"
    ]
```

And in `test_harbor_dataset_curate_cli.py`:

```python
def test_dataset_curate_writes_an_envelope_and_prints_its_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    curation = tmp_path / "c.toml"
    curation.write_text("[apps]\n")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
            "--out",
            str(tmp_path / "envelope"),
        ]
    )

    captured = capsys.readouterr().out
    assert exit_code == 0
    assert "manifest_digest=sha256:" in captured
    assert "logical_bytes=" in captured
    assert "unique_bytes=" in captured
    assert "dedup_ratio=" in captured


def test_dataset_curate_exits_three_when_a_server_is_uncurated(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )
    curation = tmp_path / "c.toml"
    curation.write_text("[apps]\n")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
            "--out",
            str(tmp_path / "envelope"),
        ]
    )

    assert exit_code == 3


def test_dataset_curate_exits_five_on_an_expected_digest_mismatch(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    curation = tmp_path / "c.toml"
    curation.write_text("[apps]\n")

    exit_code = main(
        [
            "dataset-curate",
            str(source),
            "--curation",
            str(curation),
            "--out",
            str(tmp_path / "envelope"),
            "--expect-manifest-digest",
            f"sha256:{'0' * 64}",
        ]
    )

    assert exit_code == 5
```

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_curate.py \
  services/api/tests/test_harbor_dataset_curate_cli.py -x -q 2>&1 | tail -20
```

Expected RED: determinism assertions fail or the CLI subcommand does not exist.

- [ ] **Step 2: Implement determinism, `conversion_failures`, and the subcommand**

Sort `objects` by digest, `apps` by identity, `conversion_failures` by `source_task_id`; keep `tasks` in ordinal order. Build the provenance record from the curation file's declared values and the source revision; **no `datetime.now()` anywhere in the emitted document**.

Map each unconvertible member to a `FailureCategory` from V1's closed list — missing instruction or rubric to `missing_instruction_or_criteria`, a declared/computed digest disagreement to `identity_collision_or_unstable_digest`, an unreadable or non-strict tree to `unsupported_source_shape`, an absent image or verifier to `missing_image_or_verifier`.

Add `dataset-curate` with `path`, `--curation`, `--out`, `--expect-manifest-digest`, `--limit`, and `--metrics-json`. `_run_dataset_curate` prints one line per metric so Task 6 can capture them without parsing prose.

- [ ] **Step 3: GREEN and commit**

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_curate.py \
  services/api/tests/test_harbor_dataset_curate_cli.py -q 2>&1 | tail -10
uv run ruff format .
```

```bash
git add services/api/src/ge_api/services/harbor_dataset_curate.py \
  services/api/src/ge_api/cli.py \
  services/api/tests/test_harbor_dataset_curate.py \
  services/api/tests/test_harbor_dataset_curate_cli.py
git commit -m "feat(api): deterministic curation with a dataset-curate subcommand"
```

---

### Task 5: The frozen 20-item sample and E2 two-database determinism

**Files:**
- Create: `curation/frozen-sample.toml`, `services/api/tests/test_harbor_dataset_sample.py`

This is the first task that touches `/Volumes`. It reads the 20 sample datasets and the APEX corpus and writes envelopes to local disk. Nothing after Task 6 may read the mount.

- [ ] **Step 1: Re-derive the sample split from the mount and freeze it**

```bash
set -o pipefail
cd /Volumes/datasets/harbor-datasets
for pair in \
  "aa-omniscience|1" "apex-swe|1-aws-s3-snapshots" \
  "handbook|finance_meridian_partners_158b9045" "apex-accounting|world-9-task-13" \
  "gdpval|accountants-and-auditors-43dc9778" "healthbench|theme-communication-020af6dd" \
  "apex-swe-observability|0xpolygon-bor-1710" "ale|agriculture-env-crop-rotation-d02" \
  "aa-briefcase-lite|w1-t1" "genebench-pro|carrier-cnv-pseudogene-residual-risk" \
  "prbench|finance-accounting-financial-statement-analysis-0d3f1d80" "apex-agents|128-jr-1" \
  "rli|3d-animations-for-earbud-product-004" "fortress-adversarial|0003-adv" \
  "officeqa|uid0001" "researchrubrics|ai-ml-6a605351" \
  "scipredict-nbk|68af5550cbf934a01b45c68f" "financemath|test-0" \
  "enterpriseops|calendar-0349e59e" "mcp-atlas|airtable-alchemy-brave-search-7b5b25a3"; do
  ds="${pair%%|*}"; t="${pair##*|}"; p="$ds/tasks/$t"
  printf '%-24s %-52s present=%s solution=%s mcp=%s\n' "$ds" "$t" \
    "$([ -d "$p" ] && echo yes || echo NO)" \
    "$([ -d "$p/solution" ] && echo yes || echo no)" \
    "$(grep -c '^\[\[environment.mcp_servers\]\]' "$p/task.toml" 2>/dev/null || echo 0)"
done | tee /tmp/p116-m4-sample-census.txt
```

Expected: all 20 `present=yes`; `handbook`, `ale`, `enterpriseops` are the three with `solution=no`, independently corroborating their `partially_blocked` inventory status. Record the census; it is the evidence behind the split.

Write `curation/frozen-sample.toml` with one block per member carrying `dataset`, `task`, `subset`, `expected_code` (for `expected_refusal` members), and a one-line `reason` citing the recorded fact. **If the census contradicts this plan's proposed split for any member, amend that member's row with the observed reason and say so in the handoff — do not drop or replace a member.**

- [ ] **Step 2: Write the failing E2 test**

```python
@pytest.mark.apex
async def test_the_frozen_sample_publishes_identically_into_two_databases(
    sample_envelope: Path,
    first_session_scope: SessionScope,
    second_session_scope: SessionScope,
) -> None:
    """116-E2, literally.

    Two independently created databases. Not one database imported twice --
    that would prove replay, which M2 already proves. The claim here is that
    the projection is a function of the manifest bytes and nothing else.
    """
    digest = digest_bytes((sample_envelope / MANIFEST_NAME).read_bytes())

    first = await publish(sample_envelope, digest, first_session_scope)
    second = await publish(sample_envelope, digest, second_session_scope)

    assert first.status == second.status == "accepted"
    assert first.task_total == second.task_total
    assert first.app_total == second.app_total
    assert first.private_app_total == second.private_app_total

    left = await read_envelope_projection(first_session_scope)
    right = await read_envelope_projection(second_session_scope)

    assert left == right
    assert (
        json.dumps(left, sort_keys=True).encode()
        == json.dumps(right, sort_keys=True).encode()
    )


@pytest.mark.apex
async def test_every_expected_refusal_member_returns_its_frozen_code(
    session_scope: SessionScope,
) -> None:
    """No member is silently replaced, and no refusal is silently accepted."""
    sample = read_frozen_sample(Path("curation/frozen-sample.toml"))
    refusals = [m for m in sample.members if m.subset == "expected_refusal"]

    assert len(refusals) == 8

    observed: dict[str, str] = {}
    for member in refusals:
        if member.expected_code is None:
            continue
        report = await publish_member(member, session_scope)
        observed[member.key] = report.diagnostics[0].code

    for member in refusals:
        if member.expected_code is not None:
            assert observed[member.key] == member.expected_code


@pytest.mark.apex
def test_every_frozen_member_is_present_on_the_mount_or_recorded_absent() -> None:
    sample = read_frozen_sample(Path("curation/frozen-sample.toml"))

    assert len(sample.members) == 20
    for member in sample.members:
        root = HARBOR_DATASETS / member.dataset / "tasks" / member.task
        assert root.is_dir() or member.absent_reason is not None
```

- [ ] **Step 3: Curate the sample and run E2**

```bash
set -o pipefail
cd /Users/djb/Projects/general-environments/.worktrees/devin-p1-116-m4
export P116_SAMPLE_ENVELOPE=/Users/djb/p116-m4/sample-envelope
mkdir -p "$P116_SAMPLE_ENVELOPE"
uv run ge-ingest dataset-curate /Volumes/datasets/harbor-datasets \
  --curation curation/frozen-sample.toml \
  --out "$P116_SAMPLE_ENVELOPE" \
  --metrics-json /tmp/p116-m4-sample-metrics.json 2>&1 | tee /tmp/p116-m4-sample-curate.txt
```

```bash
set -o pipefail
export P116_DB_A=ge_test_p116_m4_e2a_$(date +%Y%m%d%H%M%S)
export P116_DB_B=ge_test_p116_m4_e2b_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_DB_A"
createdb -h localhost -U ge "$P116_DB_B"
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_DB_A"
export GE_API_SECOND_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_DB_B"
uv run pytest services/api/tests/test_harbor_dataset_sample.py -q -m apex 2>&1 | tail -20
```

Expected GREEN: three tests pass, 12 publishable members accepted, 8 expected-refusal members returning their frozen codes or recorded as curator conversion failures.

- [ ] **Step 4: Commit**

```bash
git add curation/frozen-sample.toml services/api/tests/test_harbor_dataset_sample.py
git commit -m "test(api): frozen 20-item sample determinism across two databases"
```

---

### Task 6: Curate all 480 APEX tasks, upload once, and measure

**Files:**
- Create: `services/api/tests/test_z_harbor_dataset_apex.py`
- Modify: `services/api/src/ge_api/services/harbor_dataset_curate.py` (metrics only, if the run shows a gap)

This is the **single SMB read of the corpus** and the **single GCS upload**. After Step 3 the mount is not touched again by any step in this plan.

- [ ] **Step 1: Re-measure the corpus for the record**

```bash
set -o pipefail
cd /Volumes/datasets/harbor-datasets/apex-agents
{
  echo "task_dirs=$(find tasks -maxdepth 1 -mindepth 1 -type d | wc -l | tr -d ' ')"
  echo "dataset_toml_entries=$(grep -c '^\[\[tasks\]\]' tasks/dataset.toml)"
  echo "worlds=$(grep -h '^apex_world_id' tasks/*/task.toml | sort -u | wc -l | tr -d ' ')"
  echo "mcp_declarations=$(grep -hc '^\[\[environment.mcp_servers\]\]' tasks/*/task.toml | paste -sd+ - | bc)"
  echo "hardlinked_files=$(find tasks -type f -links +1 | wc -l | tr -d ' ')"
  echo "distinct_images=$(grep -h '^docker_image' tasks/*/task.toml | sort -u | wc -l | tr -d ' ')"
  echo "mcp_field_keys=$(for f in tasks/*/task.toml; do awk '/^\[\[environment.mcp_servers\]\]/{f=1;next} /^\[/{f=0} f && /=/{split($0,a,"="); gsub(/[ \t]/,"",a[1]); print a[1]}' "$f"; done | sort -u | paste -sd, -)"
  echo "distinct_subsets=$(for f in tasks/*/task.toml; do awk '/^\[\[environment.mcp_servers\]\]/{f=1;next} /^\[/{f=0} f && /^name/{gsub(/name = |"/,""); printf "%s,",$0}' "$f"; echo; done | sort -u | wc -l | tr -d ' ')"
} | tee /tmp/p116-m4-corpus-facts.txt
```

Expected, matching the pre-plan measurement exactly: `task_dirs=480`, `dataset_toml_entries=480`, `worlds=33`, `mcp_declarations=4376`, `hardlinked_files=0`, `distinct_images=1`, `mcp_field_keys=args,command,name,transport`, `distinct_subsets=2`. **A disagreement means the corpus moved under this plan; stop and report it rather than adjusting the plan's numbers.**

- [ ] **Step 2: Curate the full corpus**

```bash
set -o pipefail
cd /Users/djb/Projects/general-environments/.worktrees/devin-p1-116-m4
export P116_APEX_ENVELOPE=/Users/djb/p116-m4/apex-envelope
mkdir -p "$P116_APEX_ENVELOPE"
df -h /Users | tee /tmp/p116-m4-disk-before.txt
/usr/bin/time -l uv run ge-ingest dataset-curate \
  /Volumes/datasets/harbor-datasets/apex-agents \
  --curation curation/apex-agents.curation.toml \
  --out "$P116_APEX_ENVELOPE" \
  --metrics-json /tmp/p116-m4-apex-metrics.json 2>&1 | tee /tmp/p116-m4-apex-curate.txt
du -sh "$P116_APEX_ENVELOPE" | tee /tmp/p116-m4-envelope-size.txt
df -h /Users | tee /tmp/p116-m4-disk-after.txt
```

Expected: exit 0, 480 tasks in the manifest, 11 apps, `logical_bytes` within 1% of **169,497,556,000** and `unique_bytes` near **11.3-11.9 GB** for a dedup ratio near **14-15x**. `du -sh` on the envelope is the honest disk figure and should be close to `unique_bytes`, not to `logical_bytes` — if it is near 169 GB the hardlinking silently degraded to copying and the run must stop.

**Prediction, recorded before the run so a wrong one is visible:** `logical_bytes=169.5 GB`, `unique_bytes` between 11.3 and 11.9 GB, `object_count` between 6,000 and 20,000, envelope `du -sh` between 12 GB and 14 GB. The 11.32 GB figure is from an earlier measured run recorded in the CLI's own `--no-layers` help; the 11.84 GB figure is this plan's per-world floor. If the measured value falls outside 11.0-12.5 GB, report the gap and its cause rather than restating the prediction as the result.

- [ ] **Step 3: Run the curator a second time and compare — determinism at corpus scale**

```bash
set -o pipefail
export P116_APEX_ENVELOPE_B=/Users/djb/p116-m4/apex-envelope-b
mkdir -p "$P116_APEX_ENVELOPE_B"
uv run ge-ingest dataset-curate \
  /Volumes/datasets/harbor-datasets/apex-agents \
  --curation curation/apex-agents.curation.toml \
  --out "$P116_APEX_ENVELOPE_B" 2>&1 | tail -5
shasum -a 256 \
  "$P116_APEX_ENVELOPE/harbor-dataset-manifest.v1.json" \
  "$P116_APEX_ENVELOPE_B/harbor-dataset-manifest.v1.json" \
  | tee /tmp/p116-m4-determinism.txt
diff <(cd "$P116_APEX_ENVELOPE/objects" && find . -type f | sort) \
     <(cd "$P116_APEX_ENVELOPE_B/objects" && find . -type f | sort) \
  && echo "OBJECT_INVENTORY_IDENTICAL"
```

Expected: the two digests are equal and `OBJECT_INVENTORY_IDENTICAL` prints. **This is the last command in the plan that reads `/Volumes`.**

- [ ] **Step 4: Upload and import through the merged write path**

```bash
set -o pipefail
export P116_APEX_DB=ge_test_p116_m4_apex_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_APEX_DB"
export GE_API_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_APEX_DB"
export GE_API_STORAGE_BACKEND=gcs
export GE_API_GCS_BUCKET=general-envs-poc-20260824-cas
uv run alembic -c services/api/alembic.ini upgrade head 2>&1 | tail -5
DIGEST=$(shasum -a 256 "$P116_APEX_ENVELOPE/harbor-dataset-manifest.v1.json" | awk '{print "sha256:"$1}')
echo "expected-digest=$DIGEST" | tee /tmp/p116-m4-apex-digest.txt
/usr/bin/time -l uv run ge-ingest dataset "$P116_APEX_ENVELOPE" \
  --expected-digest "$DIGEST" 2>&1 | tee /tmp/p116-m4-apex-import.txt
```

Expected: `accepted`, `tasks=480`, `apps=11`, `private=11`, and a wall-clock figure recorded. No new publisher logic is involved — this is M2's upload phase and M3's publication transaction, unmodified.

- [ ] **Step 5: Record the measurement table**

```bash
set -o pipefail
psql -h localhost -U ge -d "$P116_APEX_DB" -At -F'|' -c "
  SELECT 'tasks', count(*) FROM canonical_dataset_tasks
  UNION ALL SELECT 'private_apps', count(*) FROM dataset_private_apps
  UNION ALL SELECT 'private_components', count(*) FROM canonical_dataset_private_components
  UNION ALL SELECT 'reviewed_components', count(*) FROM canonical_dataset_components
  UNION ALL SELECT 'catalog_apps', count(*) FROM catalog_apps
  UNION ALL SELECT 'attempts', count(*) FROM import_attempts;
" | tee /tmp/p116-m4-rowcounts.txt
psql -h localhost -U ge -d "$P116_APEX_DB" -At -c "
  SELECT pg_size_pretty(sum(pg_total_relation_size(c.oid)))
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE n.nspname = 'public' AND c.relkind = 'r';
" | tee /tmp/p116-m4-dbsize.txt
gsutil du -s "gs://$GE_API_GCS_BUCKET" | tee /tmp/p116-m4-gcs-size.txt
```

Expected: `tasks=480`, `private_apps=11`, `private_components=11`, `reviewed_components=0`, `catalog_apps=0` (the shared catalog is untouched — M3's whole claim), `attempts=1`.

- [ ] **Step 6: Commit the corpus-scale test file**

```bash
git add services/api/tests/test_z_harbor_dataset_apex.py
git commit -m "test(api): corpus-scale APEX coverage behind the apex marker"
```

---

### Task 7: Prove the source is offline and every byte comes from GCS

**Files:**
- Modify: `services/api/tests/test_z_harbor_dataset_apex.py`

No step in this task may read `/Volumes/datasets`. The envelope on local disk is also not the byte source — materialization goes through `GcsStorage`.

- [ ] **Step 1: Write the failing source-offline tests**

```python
@pytest.mark.apex
async def test_every_materialized_byte_arrived_through_gcs(
    apex_dataset_id: uuid.UUID, session_scope: SessionScope
) -> None:
    """116-E3/E4's offline claim, method 1 of 2.

    The materializer has exactly one source. Wrapping GcsStorage in the
    recording adapter and asserting that the set of digests it served equals
    the set the manifest declares means no byte could have come from
    anywhere else -- there is no other code path that could have produced
    one. Method 2 (the opensnoop capture in Step 3) observes the syscalls
    directly, because an argument about code paths is not an observation.
    """
    storage = RecordingStorage(gcs_storage())
    declared = await declared_object_digests(session_scope, apex_dataset_id)

    with tempfile.TemporaryDirectory() as raw:
        target = Path(raw)
        for digest in sorted(declared):
            await storage.materialise_dir(
                digest, target / digest.removeprefix("sha256:")
            )

    served = {call.digest for call in storage.calls if call.kind == "materialise_dir"}

    assert served == declared
    assert all(call.backend == "gcs" for call in storage.calls)


@pytest.mark.apex
async def test_representative_tasks_materialize_with_matching_harbor_digests(
    apex_dataset_id: uuid.UUID, session_scope: SessionScope
) -> None:
    """Smallest, median, and largest, by the measured sizes.

    world425-amk-01 is 15.7 MB, w127-ah-task-3 is 217.7 MB, world-221-hy-05
    is 2.12 GB. That largest one is the first measured multi-gigabyte member
    this ticket has ever had -- the proof packet explicitly declined to make
    a 2 GB claim without one.
    """
    storage = gcs_storage()
    for harbor_name in (
        "apex-agents/world425-amk-01",
        "apex-agents/w127-ah-task-3",
        "apex-agents/world-221-hy-05",
    ):
        row = await task_row(session_scope, apex_dataset_id, harbor_name)
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw) / "tree"
            await materialise_task(storage, row, target)

            assert harbor_content_digest(target) == row.bundle_digest
            assert parse_bundle(target).name == harbor_name


@pytest.mark.apex
async def test_no_row_or_manifest_field_embeds_a_storage_url(
    apex_dataset_id: uuid.UUID, session_scope: SessionScope
) -> None:
    """116-E4: bytes are bound by digest, never by URL."""
    projection = await read_envelope_projection(session_scope, apex_dataset_id)
    blob = json.dumps(projection, sort_keys=True)

    for scheme in ("gs://", "s3://", "https://storage.googleapis.com", "X-Goog"):
        assert scheme not in blob
```

- [ ] **Step 2: Make SMB unavailable for the process and run method 1**

```bash
set -o pipefail
cd /Users/djb/Projects/general-environments/.worktrees/devin-p1-116-m4
unset P116_APEX_ENVELOPE P116_APEX_ENVELOPE_B
export GE_API_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_APEX_DB"
export GE_API_STORAGE_BACKEND=gcs GE_API_GCS_BUCKET=general-envs-poc-20260824-cas
uv run pytest services/api/tests/test_z_harbor_dataset_apex.py -q -m apex \
  -k "materialized or storage_url" 2>&1 | tee /tmp/p116-m4-offline.txt | tail -20
```

Expected: all pass. The corpus mount stays mounted and untouched — the claim being proved is that the code does not reach for it, and unmounting the principal's only copy to prove that would be a destructive way to learn less.

- [ ] **Step 3: Run method 2 — direct syscall observation**

```bash
set -o pipefail
uv run pytest services/api/tests/test_z_harbor_dataset_apex.py -q -m apex \
  -k "materialized" & PYTEST_PID=$!
sudo fs_usage -w -f filesys "$PYTEST_PID" 2>/dev/null \
  | grep -c '/Volumes/datasets' | tee /tmp/p116-m4-fsusage-hits.txt
wait "$PYTEST_PID"
```

Expected: `0` in `/tmp/p116-m4-fsusage-hits.txt`, and the pytest run exits 0. **If `fs_usage`/`opensnoop` cannot run without an SIP change or a credential this step is marked, skipped, and reported as skipped** — method 1 stands alone and the handoff says the offline claim rests on one method, not two (CLAUDE.md standing intuition #7).

- [ ] **Step 4: Run stock Harbor against the three representative materialized tasks**

```bash
set -o pipefail
export P116_MATERIALIZED=/Users/djb/p116-m4/materialized
mkdir -p "$P116_MATERIALIZED"
for name in world425-amk-01 w127-ah-task-3 world-221-hy-05; do
  uv run python -m ge_api.tools.materialize_task \
    --dataset apex-agents/apex-agents --task "apex-agents/$name" \
    --out "$P116_MATERIALIZED/$name" 2>&1 | tail -3
  harbor validate "$P116_MATERIALIZED/$name" 2>&1 | tail -5
done | tee /tmp/p116-m4-harbor-validate.txt
harbor run "$P116_MATERIALIZED/world425-amk-01" --agent nop 2>&1 \
  | tail -20 | tee /tmp/p116-m4-harbor-run.txt
```

Expected: `harbor validate` accepts all three materialized trees, and the nop run completes the environment/verifier lifecycle. **No paid agent and no judge credential is set**, so this proves the task is materializable and structurally valid to stock Harbor and claims nothing about a score. If `harbor run` needs Docker and Docker is unavailable, mark and report that; validation alone is still the E4 requirement's "stock Harbor validates" half.

- [ ] **Step 5: Commit**

```bash
git add services/api/tests/test_z_harbor_dataset_apex.py
git commit -m "test(api): source-offline materialization from GCS alone"
```

---

### Task 8: Full 480 fidelity, a second clean database, and the deferred trigger cost

**Files:**
- Modify: `services/api/tests/test_z_harbor_dataset_apex.py`
- Create (conditional): `services/api/migrations/versions/20260825_0300_116_task_binding_row_local.py`
- Modify (conditional): `services/api/tests/test_migrations.py`, `services/api/tests/test_harbor_dataset_constraints.py`

- [ ] **Step 1: Write the failing fidelity tests**

```python
@pytest.mark.apex
async def test_all_480_members_are_present_in_dataset_toml_order(
    apex_dataset_id: uuid.UUID, session_scope: SessionScope
) -> None:
    rows = await ordered_member_rows(session_scope, apex_dataset_id)

    assert len(rows) == 480
    assert [row.ordinal for row in rows] == list(range(480))
    assert len({row.harbor_name for row in rows}) == 480


@pytest.mark.apex
async def test_every_declared_harbor_digest_matches_after_materialization(
    apex_dataset_id: uuid.UUID, session_scope: SessionScope
) -> None:
    """116-E4's central claim, for all 480 and not a sample.

    The merged CLI's default spot-checks max(10, 5%) because rehashing means
    reading the whole logical corpus. Here the whole logical corpus is what
    is under test, so every one is rehashed.
    """
    storage = gcs_storage()
    rows = await ordered_member_rows(session_scope, apex_dataset_id)

    mismatches: list[tuple[str, str, str]] = []
    for row in rows:
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw) / "tree"
            await materialise_task(storage, row, target)
            actual = harbor_content_digest(target)
            if actual != row.bundle_digest:
                mismatches.append((row.harbor_name, row.bundle_digest, actual))

    assert mismatches == []


@pytest.mark.apex
async def test_the_eleven_mcp_trees_and_two_subsets_survive_the_round_trip(
    apex_dataset_id: uuid.UUID, session_scope: SessionScope
) -> None:
    """The measured topology, asserted rather than assumed.

    Eleven distinct source trees; exactly two distinct per-task subsets --
    452 tasks with nine servers and 28 with eleven. A collapse to one subset
    would mean per-task MCP selection was lost, and every task would still
    import cleanly.
    """
    apps = await private_app_rows(session_scope, apex_dataset_id)
    rows = await ordered_member_rows(session_scope, apex_dataset_id)

    assert len(apps) == 11
    assert len({app.component_digest for app in apps}) == 11

    subsets = Counter(tuple(sorted(row.app_identities)) for row in rows)

    assert len(subsets) == 2
    assert sorted(subsets.values()) == [28, 452]
    assert sorted(len(subset) for subset in subsets) == [9, 11]


@pytest.mark.apex
async def test_agent_and_grader_image_references_stay_distinguishable(
    apex_dataset_id: uuid.UUID, session_scope: SessionScope
) -> None:
    """One agent image for all 480; the grader is built per task.

    `docker_image = "apex-agents-env:0.2.0"` appears in all 480 task.toml
    files and `[verifier].environment_mode = "separate"` with no verifier
    docker_image means Harbor builds the grader from tests/. Both facts must
    still be readable after import, from the preserved task.toml bytes.
    """
    rows = await ordered_member_rows(session_scope, apex_dataset_id)
    images = {row.image_ref for row in rows}
    modes = {row.verifier_environment_mode for row in rows}

    assert images == {"apex-agents-env:0.2.0"}
    assert modes == {"separate"}


@pytest.mark.apex
async def test_a_second_clean_database_produces_an_identical_projection(
    apex_dataset_id: uuid.UUID,
    session_scope: SessionScope,
    second_session_scope: SessionScope,
) -> None:
    """116-E4's final clause, at 480 rows."""
    left = await read_envelope_projection(session_scope, apex_dataset_id)
    right_id = await publish_apex(second_session_scope)
    right = await read_envelope_projection(second_session_scope, right_id)

    left_blob = json.dumps(left, sort_keys=True).encode()
    right_blob = json.dumps(right, sort_keys=True).encode()

    assert left_blob == right_blob
    assert len(left["tasks"]) == 480
```

- [ ] **Step 2: Run the fidelity suite and the second-database compare**

```bash
set -o pipefail
export P116_APEX_DB_B=ge_test_p116_m4_apexb_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_APEX_DB_B"
export GE_API_SECOND_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_APEX_DB_B"
uv run alembic -c services/api/alembic.ini upgrade head 2>&1 | tail -3
/usr/bin/time -l uv run pytest services/api/tests/test_z_harbor_dataset_apex.py \
  -q -m apex 2>&1 | tee /tmp/p116-m4-fidelity.txt | tail -25
```

Expected: all pass, `subsets == {(9 servers): 452, (11 servers): 28}`, and both projections byte-identical.

- [ ] **Step 3: Measure the deferred task-binding trigger at 480 tasks (M3's deferral)**

`validate_canonical_task_app_binding()` is a `FOR EACH ROW` constraint trigger, and on every fired row it scans *every* `canonical_dataset_tasks` row of the dataset and unnests its `app_identities`. At 480 tasks averaging 9.1 identities that is 480 firings × 480 rows × ~9.1 identities ≈ **2.1 million unnested rows and ~4.2 million index probes**, all at `COMMIT`. Measure it:

```bash
set -o pipefail
export P116_TRIGGER_DB=ge_test_p116_m4_trig_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_TRIGGER_DB"
export GE_API_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_TRIGGER_DB"
uv run alembic -c services/api/alembic.ini upgrade head 2>&1 | tail -3
psql -h localhost -U ge -d "$P116_TRIGGER_DB" -c "SET log_min_duration_statement = 0;" >/dev/null
DIGEST=$(cat /tmp/p116-m4-apex-digest.txt | cut -d= -f2)
/usr/bin/time -l uv run ge-ingest dataset "$P116_APEX_ENVELOPE" \
  --expected-digest "$DIGEST" 2>&1 | tee /tmp/p116-m4-trigger-timed.txt | tail -5
psql -h localhost -U ge -d "$P116_TRIGGER_DB" -At -c "
  SELECT sum(total_exec_time)::int, sum(calls)
    FROM pg_stat_statements
   WHERE query ILIKE '%canonical_dataset_tasks member%';
" 2>/dev/null | tee /tmp/p116-m4-trigger-cost.txt
```

**Stated bound: the single publication transaction must commit in under 300 seconds.** That figure is chosen because it is under the merged code's 30 s `lock_timeout` × 10 and well inside the V1 contract's 24 h job deadline, while still being slow enough to be worth fixing; an operator waiting five minutes on a `COMMIT` is tolerable, twenty is not.

- [ ] **Step 4: If and only if the bound is exceeded, apply the narrowest trigger change**

Do not touch the two component-side triggers and do not weaken coverage. The narrowest change is to make the **tasks-side** trigger row-local: when firing on `canonical_dataset_tasks`, validate only `NEW.app_identities` rather than re-scanning every member of the dataset. Coverage is unchanged — each task row's identities are validated when that row is inserted or updated, and any later change to a component still re-checks the whole dataset through `trg_canonical_task_app_binding_reviewed`/`_private`, which fire ~11 times rather than 480. The cost drops from ~4.2 M probes to ~4,400.

Create `services/api/migrations/versions/20260825_0300_116_task_binding_row_local.py`, revision `116c1d2e3f40`, down revision `116b1c2d3e4f`. Replace the function with a `TG_TABLE_NAME`-dispatching version: the `canonical_dataset_tasks` branch checks `NEW.app_identities` alone; the component branches keep the existing dataset-wide query verbatim. Add to `test_harbor_dataset_constraints.py` a raw-SQL case proving the row-local branch still rejects a task row naming an unbound identity, and a case proving deleting a component still rejects while a task references it. Add to `test_migrations.py` the exact parent/head assertion and a guarded downgrade.

Then re-run Step 3 and record both numbers. **Report the before and after even if the change was not needed** — "measured at N seconds, under the 300 s bound, no change made" is the required output of this step, not silence.

- [ ] **Step 5: Commit**

```bash
set -o pipefail
uv run ruff format .
git add services/api/tests/test_z_harbor_dataset_apex.py
git add services/api/migrations/versions/20260825_0300_116_task_binding_row_local.py \
  services/api/tests/test_migrations.py \
  services/api/tests/test_harbor_dataset_constraints.py 2>/dev/null || true
git commit -m "test(api): full 480-task fidelity and deferred trigger cost at scale"
```

---

### Task 9: Fold the M3 nitpicks, run the gate, enforce the line cap, and get an independent review

**Files:**
- Modify: `services/api/src/ge_api/cli.py`, `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Modify: `services/api/tests/test_harbor_dataset_import_cli.py`, `services/api/tests/test_harbor_dataset_reports.py`

- [ ] **Step 1: Write the two failing nitpick tests**

```python
def test_a_manifest_digest_with_a_trailing_newline_is_not_recorded() -> None:
    """M3 deferral 1: `re.match` accepts a trailing newline; `$` matches
    before a final \\n. The database CHECK this guard mirrors does not, so
    the guard was admitting exactly the values the column rejects -- the one
    thing the comment beside it says it must never do.
    """
    from ge_api.cli import _MANIFEST_DIGEST_RE

    assert _MANIFEST_DIGEST_RE.fullmatch(f"sha256:{'a' * 64}") is not None
    assert _MANIFEST_DIGEST_RE.fullmatch(f"sha256:{'a' * 64}\n") is None
    assert _MANIFEST_DIGEST_RE.fullmatch(f"sha256:{'a' * 64}trailing") is None
```

```python
def test_attempt_identity_still_raises_under_optimised_python(
    tmp_path: Path,
) -> None:
    """M3 deferral 2: `python -O` strips `assert`.

    These asserts guard the readback surface that exists *because* the report
    is gone. Under -O the three checks vanish and the function falls through
    to the behaviour its own docstring calls the worse failure mode -- an
    empty version reading as a version.
    """
    script = tmp_path / "probe.py"
    script.write_text(
        "from ge_api.services.harbor_dataset_publish import _attempt_identity\n"
        "from types import SimpleNamespace\n"
        "row = SimpleNamespace(\n"
        "    dataset_org='o', dataset_name='n',\n"
        "    dataset_version=None, dataset_manifest_digest='sha256:' + 'a'*64,\n"
        ")\n"
        "try:\n"
        "    _attempt_identity(row)\n"
        "except Exception as exc:\n"
        "    print(type(exc).__name__)\n"
        "else:\n"
        "    print('NO_ERROR')\n"
    )

    result = subprocess.run(
        [sys.executable, "-O", str(script)],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() != "NO_ERROR"
```

```bash
set -o pipefail
p116_use_unique_db 9
uv run pytest services/api/tests/test_harbor_dataset_import_cli.py \
  services/api/tests/test_harbor_dataset_reports.py -x -q \
  -k "trailing_newline or optimised" 2>&1 | tail -20
```

Expected RED: the first fails because `_MANIFEST_DIGEST_RE` has no `fullmatch` semantics at the call site and the pattern's `$` accepts a trailing newline; the second prints `NO_ERROR`.

- [ ] **Step 2: Apply both fixes**

In `cli.py:890`, change `_MANIFEST_DIGEST_RE.match(...)` to `_MANIFEST_DIGEST_RE.fullmatch(...)` and change the pattern's `$` to `\Z`. Keep the comment; extend it with the newline reason.

In `harbor_dataset_publish.py:688-700`, replace the three `assert` statements with an explicit check that raises `RuntimeError` naming the row id and the NULL component. Keep the docstring verbatim — it is the reason the check exists.

- [ ] **Step 3: Format, run the full gate, and enforce the cap**

```bash
set -o pipefail
export P116_FULL_DB=ge_test_p116_m4_full_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_FULL_DB"
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_FULL_DB"
uv run ruff format .
make check
```

Expected: ruff, formatting, mypy, all non-Docker Python tests, Vitest, and Playwright pass. The `apex`-marked tests are deselected here by design and must be reported as deselected, not as passing — they were run in Tasks 5-8 against the real corpus and their evidence files are the record. No ticket-named M4 test may be silently skipped.

```bash
set -o pipefail
git diff --numstat dd839dd -- services/api/src packages/ge-core/src \
  | awk '$1 ~ /^[0-9]+$/ { added += $1 } END { print "human-authored production additions=" added; if (added > 2500) exit 2; if (added > 2300) exit 1 }'
wc -l curation/*.toml curation/README.md
```

Expected: exit 0 and at most `2300`. The second command exists so the curation files' size is stated rather than hidden — they are data outside the measured paths, and a reviewer should see how much of the milestone's substance lives there.

- [ ] **Step 4: Confirm nothing outside this milestone moved**

```bash
set -o pipefail
git diff --name-only dd839dd | tee /tmp/p116-m4-changed-files.txt
git diff --stat dd839dd -- \
  services/api/src/ge_api/db/tables/catalog.py \
  services/api/src/ge_api/routers/authoring.py \
  services/api/src/ge_api/services/app_selection.py \
  services/api/migrations/versions/20260825_0100_116_canonical_dataset_publication.py \
  services/api/migrations/versions/20260825_0200_116_private_apps_and_import_attempts.py
```

Expected: the second command prints nothing. M4 curates and proves; it does not reopen M2's or M3's schema. A nonempty diff here means the implementation drifted and must be reverted to the planned shape.

- [ ] **Step 5: Lightweight independent Devin review against the real diff**

```bash
set -o pipefail
devin -p --permission-mode auto -- "Review only the git diff from dd839dd in this repository for ticket 116 M4. Read the approved design at /Users/djb/Projects/docs-obs/General-Environments/proofs/p1/116-harbor-dataset-import.md (sections 'Actual frozen sample', 'Principal-ratified full APEX pilot', 'Provenance and private app contract', and the 'M3 rulings' and 'M3 merged' records at the end) and the plan at docs/superpowers/plans/2026-08-25-canonical-apex-publication.md. Report the exact changed-file count you inspected. Check: the curator synthesizes no AppDefinition field and refuses instead, with a named field in every gap; deduplication is by content digest and never reads st_nlink; the envelope hardlinks rather than copies and cannot silently degrade to copying; ordinals come from dataset.toml order and never from sorting; the emitted manifest has no wall-clock value and every list is explicitly sorted or explicitly ordinal; no task.toml byte, bundle_path, image ref, MCP declaration, verifier mode, or artifact path is rewritten and no gs://, s3://, or https:// appears in any row or manifest field; credential values have no field and no error message echoes one; the destructive-tool review gate checks that review happened rather than its verdict; the two M3 nitpicks are actually fixed (re.fullmatch semantics including the trailing-newline case, and an assert-free check that survives -O); the source-offline proof does not read /Volumes and its two methods are independent; M2 and M3 files, ticket-113 tables, and the shared catalog are untouched; test causality is real RED-then-GREEN. Do not edit files. Return blocking findings with file and line, then advisory findings." | tee /tmp/p116-m4-independent-review.txt
```

Expected: the reviewer reports a nonzero changed-file count matching `git diff --name-only dd839dd | wc -l`, and either `no blocking findings` or concrete file/line findings. **A no-op review or a wrong file count is invalid and must be rerun** — a review that inspected the wrong directory has happened before on this ticket family.

- [ ] **Step 6: Fix every valid finding with strict RED/GREEN evidence**

For each accepted finding: add or strengthen one focused test, run it to observe the described failure, make the smallest production change, rerun that test. Before the final gate run `p116_use_unique_db 9b` and `make check` on the fresh database so committed evidence from the prior database cannot mask a migration round-trip defect. Record a one-line reason beside any rebutted finding in the handoff. Never weaken an assertion to match broken behaviour.

- [ ] **Step 7: Commit**

```bash
git add services/api/src/ge_api/cli.py \
  services/api/src/ge_api/services/harbor_dataset_publish.py \
  services/api/tests/test_harbor_dataset_import_cli.py \
  services/api/tests/test_harbor_dataset_reports.py
git commit -m "fix(api): close the M3 digest-guard and optimised-assert deferrals"
```

---

### Task 10: Real manual acceptance — 116-E2, E3, E4, and F end to end

**Files:**
- None. This task runs the shipped code as an operator would and records what it prints.

Every command here runs against native GCS and a migrated Postgres database, with no test fixture, no stub, and no paid credential. The mount is not read.

- [ ] **Step 1: Confirm the starting conditions honestly**

```bash
set -o pipefail
cd /Users/djb/Projects/general-environments/.worktrees/devin-p1-116-m4
git rev-parse HEAD | tee /tmp/p116-m4-acceptance-head.txt
git status --short
echo "--- these must be the M4 evidence artifacts, all on local disk or GCS ---"
ls -la /Users/djb/p116-m4/
gsutil ls "gs://general-envs-poc-20260824-cas" | head -5
```

Expected: a clean tree at the reviewed head, the envelope present locally, the bucket reachable.

- [ ] **Step 2: 116-E3 — replay the same manifest with the source offline**

```bash
set -o pipefail
export GE_API_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_APEX_DB"
export GE_API_STORAGE_BACKEND=gcs GE_API_GCS_BUCKET=general-envs-poc-20260824-cas
DIGEST=$(cut -d= -f2 /tmp/p116-m4-apex-digest.txt)
uv run ge-ingest dataset "$P116_APEX_ENVELOPE" --expected-digest "$DIGEST" 2>&1 \
  | tee /tmp/p116-m4-replay.txt
```

Expected: `duplicate`, exit 0, and no new rows. This is M2's replay contract holding at 480 members rather than at one.

- [ ] **Step 3: 116-E3 — one dataset identity, 480 ordered memberships, only private app registrations**

```bash
set -o pipefail
psql -h localhost -U ge -d "$P116_APEX_DB" -At -F'|' -c "
  SELECT 'dataset_identities', count(*) FROM canonical_dataset_publications
  UNION ALL SELECT 'members', count(*) FROM canonical_dataset_tasks
  UNION ALL SELECT 'ordinal_gaps', count(*) FROM (
    SELECT ordinal, row_number() OVER (ORDER BY ordinal) - 1 AS expected
      FROM canonical_dataset_tasks
  ) t WHERE t.ordinal <> t.expected
  UNION ALL SELECT 'private_apps', count(*) FROM dataset_private_apps
  UNION ALL SELECT 'reviewed_bindings', count(*) FROM canonical_dataset_components
  UNION ALL SELECT 'shared_catalog_apps', count(*) FROM catalog_apps
  UNION ALL SELECT 'shared_registry_components', count(*) FROM registry_components;
" | tee /tmp/p116-m4-e3-census.txt
```

Expected: `dataset_identities=1`, `members=480`, `ordinal_gaps=0`, `private_apps=11`, `reviewed_bindings=0`, `shared_catalog_apps=0`, `shared_registry_components=0`. The last two are the point: importing an entire 480-task corpus with eleven unknown MCP servers left the shared catalog exactly as empty as it started.

- [ ] **Step 4: 116-E3 — read the durable attempt back from a fresh process**

```bash
set -o pipefail
uv run ge-ingest dataset-attempts --dataset apex-agents/apex-agents 2>&1 \
  | tee /tmp/p116-m4-attempts.txt
```

Expected: two rows — the `accepted` publication and the `duplicate` replay — readable from a process that never ran either import.

- [ ] **Step 5: 116-E4 — the full digest sweep and the second-database compare, one more time on the final head**

```bash
set -o pipefail
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_APEX_DB"
export P116_ACCEPT_DB_B=ge_test_p116_m4_acceptb_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_ACCEPT_DB_B"
export GE_API_SECOND_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_ACCEPT_DB_B"
uv run alembic -c services/api/alembic.ini upgrade head 2>&1 | tail -3
/usr/bin/time -l uv run pytest services/api/tests/test_z_harbor_dataset_apex.py \
  -q -m apex 2>&1 | tee /tmp/p116-m4-acceptance-fidelity.txt | tail -25
```

Expected: every test passes on the final reviewed head, against a second database created after the review fixes landed.

- [ ] **Step 6: 116-F — the named suites, then the full gate**

```bash
set -o pipefail
export P116_F_DB=ge_test_p116_m4_f_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_F_DB"
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_F_DB"
uv run pytest services/api/tests/test_harbor_dataset_curate.py \
  services/api/tests/test_harbor_dataset_curate_cli.py \
  services/api/tests/test_harbor_dataset_sample.py \
  services/api/tests/test_harbor_dataset_apps.py \
  services/api/tests/test_harbor_dataset_import.py \
  services/api/tests/test_harbor_dataset_reports.py \
  services/api/tests/test_harbor_dataset_import_cli.py \
  services/api/tests/test_harbor_dataset_constraints.py -q 2>&1 | tail -15
make check
```

Expected: both exit 0. Record the Python, Vitest, and Playwright counts and the Docker deselection count — loudly, per CLAUDE.md rule 2.

- [ ] **Step 7: Write the evidence summary into the handoff**

Record, with the real numbers from the files above and not from this plan's predictions:

- corpus facts re-measured in Task 6 Step 1, and whether each matched;
- `logical_bytes`, `unique_bytes`, `object_count`, `dedup_ratio`, envelope `du -sh`, and how the last three compare to the 11.32 GB / 11.84 GB predictions;
- curation wall clock, upload wall clock, import wall clock, and the publication `COMMIT` duration;
- smallest / median / largest materialization latency;
- the trigger cost before and any after, and whether the 300 s bound was crossed;
- Postgres row counts and total relation size; GCS `du -s`;
- the sample split as it survived re-derivation, with any amended row and its reason;
- which offline-proof methods ran and which, if any, were marked and skipped;
- which `harbor` invocations ran and which needed Docker;
- production LOC against 2,300 / 2,500, and the curation files' line count;
- every rebutted review finding with its one-line reason.

- [ ] **Step 8: Hosted Devin Review after push**

Push the branch, open the PR, and let the hosted Devin Review reach a terminal state. Answer and resolve every inline thread. A ticket is incomplete until that evidence exists (CLAUDE.md rule 6).

---

## Self-review checklist

Run before claiming this milestone done. Every line is a thing that has gone wrong on this ticket family or one this plan deliberately guards.

- [ ] The curator synthesizes no field. Every `AppDefinition` value is either read from the corpus or read from a checked-in curation file, and a missing one names itself and exits 3.
- [ ] `st_nlink` appears nowhere in the curator. Dedup is by content digest, because the mount reports zero hardlinks for bytes that are demonstrably shared.
- [ ] The envelope hardlinks; `du -sh` on it is near the unique bytes, not near 169 GB.
- [ ] Ordinals come from `tasks/dataset.toml` position. No `sorted()` touches the task list.
- [ ] Two curator runs over the same tree produced byte-identical manifests and identical object inventories, at fixture scale and at 480-task scale.
- [ ] No wall clock, no RNG, no dictionary-iteration order reaches the emitted document.
- [ ] All 20 frozen sample members are accounted for. None was replaced. Any reclassified member carries its observed reason.
- [ ] Each `expected_refusal` member returned its frozen code, or is a curator `conversion_failure` with a category, and the two are not conflated.
- [ ] E2 used two independently created databases, not one database imported twice.
- [ ] All 480 members present, ordinals 0-479 with no gaps, every declared Harbor digest re-verified after materialization — all 480, not a sample.
- [ ] Eleven distinct MCP component digests; exactly two per-task subsets, 452 × 9 and 28 × 11.
- [ ] One agent image across all 480; `environment_mode = "separate"` preserved; grader still built from `tests/`.
- [ ] No `gs://`, `s3://`, `https://`, or signed URL in any task file, database row, or manifest field.
- [ ] No step after Task 6 Step 3 read `/Volumes/datasets`, and the offline claim rests on the storage-call log plus, where it could run, a direct syscall observation. Where the second method could not run, that is reported, not omitted.
- [ ] Every `harbor` invocation used nop or oracle. No paid agent, no judge credential, no score claimed.
- [ ] The deferred trigger cost was measured at 480 tasks and reported, whether or not it crossed the bound. If a change was made it is the row-local tasks-side branch only, with coverage proved unchanged.
- [ ] Both M3 nitpicks are fixed with a test that fails without the fix — the trailing-newline digest and the `-O` assert.
- [ ] `make check` is green on a database created after the last code change. Docker deselections reported loudly.
- [ ] Production additions against `dd839dd` are at or under 2,300; the curation files' line count is stated, not hidden.
- [ ] M2's and M3's migrations, ticket-113's tables, the authoring router, and the selector are untouched.
- [ ] Nothing was dropped, truncated, deleted, or unmounted. The principal's corpus is exactly as it was found.
- [ ] Independent Devin review inspected the real diff and reported a matching changed-file count; hosted review reached a terminal state with every thread resolved.
