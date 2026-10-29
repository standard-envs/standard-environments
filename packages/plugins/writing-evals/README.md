# Writing framework evaluations

Twelve Harbor tasks apply six pinned writing methods to two frozen HTML documents.
Each framework has exactly `writing-landing/<repository-name>` and
`writing-article/<repository-name>`. People judge the writing by inspecting complete
rendered revisions and anchored explanations. There is no writing-quality reward or
platform LLM judge; `output_integrity` checks technical correctness and `continue` controls stages.

The existing scored Code Review example needs only its task repository because GE
already supports its grading and artifact workflow. These writing tasks use the same
repository importer and Harbor execution. Their human-preference score policy and
rendered revision/comments interface require the GE application support described
in [writing framework evaluations](../../../okf/architectures/writing-framework-evaluations.md).
A new source framework or target alone does not require an application code change.

The standalone [prose repository](https://github.com/davidbzyk/prose) imports the six
article evals from its root `ge.toml` on default branch `main`, using Settings →
Repositories → Import evals. No generator or CLI upload is required for that path.

Connect this repository in Settings with manifest
`packages/plugins/writing-evals/ge.toml` to import the committed tasks. Settings does
not run the generator. For CLI authoring, from the repository root:

```sh
python3 packages/plugins/writing-evals/generator/generate.py
python3 packages/plugins/writing-evals/generator/generate.py --check
ge task validate packages/plugins/writing-evals/tasks/writing-landing/wordcraft --skip-quality
ge push packages/plugins/writing-evals/tasks/writing-landing/wordcraft
```

For isolated `dev_header` authoring, set `GE_IDENTITY__DEFAULT_TASK_VISIBILITY=private`
in that stack's `.env` before starting its API/worker and pushing; otherwise new
uploads use `benchmark` visibility. OIDC defaults to private. The override affects
new versions only; an owner can narrow an existing version through authenticated
`PATCH /tasks/<task_id>/visibility` with `{"visibility":"private"}`.

`--skip-quality` skips LLM authoring-quality checks; it is a partial validation gate.
Validate/import all twelve independently before calling the package accepted. Launch
the task with the chosen harness/model/reasoning setting; the recipe never chooses
them. Reviewers run serially in fresh model contexts in one shared container. They are
instructed not to read sibling reports; fresh contexts are not filesystem isolation.
The collector checks immutable recorded draft hashes, handoff order and artifact bytes.
Each task includes the GE profile, deterministic executed-instruction canaries, and root
solution/tests directories required by CLI validation. The separate verifier builds from
`tests/Dockerfile` on the same approved digest-pinned Python base, with no runtime installs.
Its bundled test entrypoint receives the exact expected `WRITING_STAGE` from each step;
it never guesses the stage from possibly missing handoff files. Step oracle solutions
remain authoritative; the root solution is a stage-zero compatibility entrypoint.

## Source and adaptation record

`sources.lock.json` records exact repositories, commits, selected upstream-relative
files, SHA256 hashes, entrypoints, dependencies and license notices. Image build
fetches those files from immutable commit URLs, rejects any mismatch and preserves
their relative paths. The fetcher rejects unsafe source IDs and paths that resolve
outside the download directory, including symlink escapes. Generated recipes contain
GE adapters and pins, not vendored upstream repositories. Each image fetches only its framework; Editorial Skills alone
also fetches the explicitly authorized `ce-noslop` companion, replacing unlocated
`stop-slop`. Upstream files are not editable prompt mirrors.

| Framework | Method preserved | Maximum completion rounds |
| --- | --- | --- |
| Wordcraft | Eight principles, complete principles and always-on, prescribed rereads | 1 |
| Marketing Skills | Seven sweeps/checklist; landing fresh four-persona panel and reassessment | 3 landing / 1 article |
| Editorial Skills | Context; separate structural, development, line, copy and web-proof diagnoses/resolutions | 1 |
| Elements of Style | Skill and complete book, then full HTML copyedit | 1 |
| Writing Skills | Core/conversation, explanatory-article genre; four fresh review lenses/integration | 3 |
| Editorial Workflow | Brief/ledger/voice/angle/outline; draft; five fresh reviews and integration/decision log | 3 |

The frozen brief preauthorizes in-scope editorial decisions, retaining decisions and
questions instead of stopping for human approval. Same-model serial review adapts
upstream model routing/parallelism. SEO, live publication, translation and print
production are outside this experiment. Editorial Skills explicitly excludes marketing
copy; Writing Skills and Editorial Workflow lack native landing modes. Their landing
tasks are recorded applicability experiments, not claims of native source support.
Closed-source factual research uses the original/brief/chart data; missing primary or
author-owned voice evidence is flagged. No new evidence may be invented.

Editorial Skills' README declares MIT but the pinned repository has no LICENSE file.
Elements of Style has no repository license notice; the included source book is dated
1918. The other source notices are fetched and hash-checked. Resolve source/fixture
redistribution rights before public extraction; this package grants no publication authority.

## Frozen inputs and outputs

`inputs/{landing,article}/` contain identical per-genre bytes for all frameworks:
`original.html`, `manifest.json`, `brief.md`, and any captured chart data. The article is
the pinned reviewer version 2, never substituted with current main. Manifests record
capture identity, removal of credentials/review controls and baseline hashes.

Large embedded images remain opaque. `html_tools.py list/show/replace` lets the agent
inspect prose by stable `ge-block-NNNN` IDs and make targeted HTML edits without dumping
base64 into context. The image includes offline Chromium for desktop/mobile proof
screenshots. Agents must inspect actual images before claiming rendered proof, and
record unavailable checks explicitly. Preserve static SVG charts, tables and embedded
images; explain substantive cuts and visual changes.

Every possible final boundary packages `original.html`, `revised.html`, `changes.json`,
`provenance.json` and `workflow.json` under `/logs/artifacts/writing/output` **before** a
separate verifier runs. `changes.json` uses the shared flat anchor/quote/reason/source
schema in `output-contract.json`; provenance binds exact baseline, source files,
adaptations and output hashes. Each HTML file is complete, self-contained and at most
4 MiB. Reports, diagnostic/context snapshots, draft snapshots and each round's complete
candidate remain under the declared `writing` artifact tree. Harbor archives and empties
its publish mount after every native step, so the root collector retains the authoritative
cumulative tree outside that mount at `/opt/writing/retained` and republishes it in full
for each separate verifier. Prior handoffs survive the next fresh role.

Source readiness is the agent's judgment. A valid early finish records `source_gate_met`;
a still-open source judgment at its limit records `round_cap`. Both may have technical
integrity 1. Invalid/missing controls, exceptions or handoffs yield integrity 0 and
`invalid_handoff`, never success. A continuing boundary has null completion reason.
Every step uses native `min_reward = { continue = 1 }`; a stop retains the successful
shorter trial. Current Harbor grader-only replay cannot replay such incomplete declared
step lists, and the package never auto-runs the model to replace them.

The oracle writes unchanged baseline HTML and explicit mechanical handoffs to exercise
artifact integrity. It does not claim a good edit or source-method acceptance. Nop
cannot supply required handoffs and gets integrity 0. See `tests/test_writing_evals.py`
for local deterministic oracle/nop/round/contract checks. Real-agent acceptance still
requires one or two authorized platform trials and inspection of their retained outputs.
The principal runs broader model/harness comparisons; do not launch all twelve with real
agents or run a second full harness sweep.

The platform Docker lane currently lacks host-attestation lifecycle files, so its
human candidates show "Verification unavailable" even when artifact integrity passes.
Retained revisions, framework stopping notes and comments remain available; this
status does not judge the writing or change existing scored-task eligibility.
