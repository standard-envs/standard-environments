---
type: research
title: "Reward scoring survey: converted graders and their source benchmarks"
description: "Which published graders write reward as 1-or-0 while they hold a partial count, and what each source benchmark and Harbor adapter scores per task; most sources score pass/fail and record per-test results beside the verdict."
tags: [reward, grading, pass-at-k, datasets, evidence]
status: stable
sources:
  - id: run-outcome-classification
    resource: "okf/architectures/run-outcome-classification.md"
  - id: swebench-grading
    resource: "https://github.com/SWE-bench/SWE-bench/blob/main/swebench/harness/grading.py"
  - id: terminal-bench-harness
    resource: "https://github.com/laude-institute/terminal-bench/blob/main/terminal_bench/harness/harness.py"
  - id: aider-benchmark
    resource: "https://github.com/Aider-AI/aider/blob/main/benchmark/benchmark.py"
  - id: bigcodebench-evaluate
    resource: "https://github.com/bigcode-project/bigcodebench/blob/main/bigcodebench/evaluate.py"
  - id: evoeval-evaluate
    resource: "https://github.com/evo-eval/evoeval/blob/main/evoeval/evaluate.py"
  - id: researchcodebench-success
    resource: "https://github.com/PatrickHua/ResearchCodeBench/blob/HEAD/calculate_success_rate_for_snippets.py"
  - id: repo2rlenv-rewards
    resource: "https://github.com/huggingface/Repo2RLEnv/blob/HEAD/docs/concepts/rewards.mdx"
  - id: plugin-mean-reward-tests
    resource: "https://github.com/davidbzyk/plugins/blob/master/plugins/archipelago-to-harbor/tests/test_reward_is_a_mean_graders.py"
verified:
  - by: "codex/t95-publication-fence"
    at: "2026-11-28T22:39:00Z"
    details: "Dependency-only: the source run-outcome-classification note gains an attestation for a generated OpenAPI description change; this reward-scoring contract is unaffected."
    method: "Read the reward contract paragraph, which defines reward as a mean and pass@k. The source note's new attestation concerns dataset pipeline API response prose, not scoring. The rest of this research note was not re-read."
    status: unknown
---

# Reward scoring survey: converted graders and their source benchmarks

The [reward contract](../architectures/run-outcome-classification.md) (2026-10-28) says a task's `reward` is a mean from 0 to 1
and a 1-or-0 is a pass@k measure under its own key (`resolved`, `all_pass`). This survey checked every published dataset against
that contract, then checked what each failing set's source benchmark does. It was read-only: no grader, bundle or publication changed.

## Findings

**Converted graders.** Of 289 published datasets (latest version each, about 171,000 tasks):

| how the published grader writes `reward` | datasets | tasks |
|---|---:|---:|
| 1-or-0 although the grader holds a partial count (tests, checks, F2P lists, criteria) | 81 | 20,333 |
| a mean already | 133 | 88,352 |
| mixed: a fraction on some task types, 1-or-0 on single-answer ones | 9 | 5,001 |
| truly binary: one check per task (one answer, one letter, one theorem), no fraction exists | 65 | 57,196 |
| unclear (judge score granularity unread: worldauditbench-threejs) | 1 | 87 |

Several of the 81 already compute the fraction and write it under another key while `reward` stays 1-or-0
(automationbench `partial_credit`, domainbench-24 `criterion_fraction`, deep-swe-1-1 `partial`, the deterministic-contract sets
`contract_score`). The board's per-family reward map reads those keys, which is why some of these sets show partial scores.

**Source benchmarks.** Of the 68 sets whose source scorer was read, none scores a task as a fraction; the other 13 are unknown:

| source per-task score (81 sets) | sets | tasks |
|---|---:|---:|
| binary: pass/fail only (10 of these are hub-authored sets whose oldest version is the author's own 1-or-0 verifier) | 50 | 13,521 |
| both: a binary verdict as the headline, plus a per-test or fraction record | 18 | 2,307 |
| unknown: the scorer is not public or was not read | 13 | 4,505 |

Harbor's own adapters agree. The adapter check covered all 90 sets surveyed (the 81 plus the 9 mixed sets), and 24 of them have a
Harbor adapter: 23 write 1-or-0 (compilebench's adapter clones the upstream tasks, whose `test.sh` writes `echo 1`/`echo 0`), and
1 writes a fraction: kramabench, a mixed set whose source scores fractions and which already writes one.

Read from source code:
- SWE-bench, `swebench/harness/grading.py` `get_resolution_status`: computes the F2P and P2P fractions and labels a task FULL,
  PARTIAL or NO; only FULL counts as resolved.
- terminal-bench, `terminal_bench/harness/harness.py` `_is_resolved`: resolved when every per-test status is PASSED; the per-test
  `parser_results` are stored with the trial. CLI-Gym and ade-bench fork this harness.
- Aider polyglot, `benchmark/benchmark.py`: one pass/fail per try (`tests_outcomes`); `pass_rate` is the share of exercises solved.
- BigCodeBench and EvoEval, `evaluate.py`: PASS or FAIL per task, with failure details; pass@k over samples.
- ResearchCodeBench, `calculate_success_rate_for_snippets.py`: pass/fail per snippet averaged over runs; the scaled rate weights by lines.
- Repo2RLEnv, `docs/concepts/rewards.mdx`: rewards are binary by design ("every expected check runs and passes").
- skillsbench and CompileBench are Harbor-native at the source: their own `test.sh` writes `echo 1`/`echo 0` from pytest's exit code
  and keeps per-test CTRF results.

So most of the 81 copy their source faithfully. Moving the fraction into `reward` departs from the source's headline score.

## Open decision

On 2026-11-11 the principal said that when a source benchmark does not give partial credit, we do not either, and raised the
cost: an all-or-nothing reward makes a near-miss (5 of 6 tests) look the same as no progress, so Harbor's lint and analyze would
read such a task as close to unsolvable. That reverses the 2026-10-31 reading of the contract (a fraction everywhere, the verdict
under `resolved`). Two options are on the table; neither is chosen:

- **Follow the source.** `reward` stays the source's 1-or-0, and the fraction the grader already counts is written beside it under
  its own key (`pass_fraction`, or the source's own: SWE-bench's F2P fraction, deep-swe's `partial`, CTRF counts). SE's Analyze
  board already shows such a key: every scored reward dimension is stored as a `reward:<dimension>` quality metric
  (`metric_registry.py`). The board keeps a grader key only when some run group has it on two or more tasks, or on every task the
  board covers ([Analyze board](../architectures/analyze-board.md)), so near-misses stay visible when the key has one name across a
  set's tasks (`pass_fraction`), not when its name varies per task. Whether Harbor's own `harbor analyze` reads keys other than
  `reward` has not been checked.
- **Fraction as reward.** The fraction becomes `reward`, the source's verdict moves to `resolved`, and each set discloses the change.

Under either option, the 81 sets fall into a few generator families, so a fix is a few generator changes, not 81 bundle edits:

| generator | sets | note |
|---|---:|---|
| `adopt_harbor_tasks.py` (Harbor-native sets adopted as-is) | 48 | one adoption-time rewrite of the reward write covers them; most already run pytest with `--ctrf` |
| `generate_deterministic_checker_tasks.py` (aider-polyglot language sets, mmau, adebench) | 8 | count the runner's test cases in the checker template |
| `generate_contract_tasks.py`, `generate_swe_class_tasks.py`, `generate_dolphinbench_tasks.py` | 9 | templates already write the mean and the verdict (`test_reward_is_a_mean_graders.py`); the published bundles predate that |
| one-off plugin generators and the judge-shim template | 9 | one change each |
| bundle-local generators (officeeditbench, automationbench, gameasg-bench, research-code-bench, terminal-bench-2, -2-1, -science) | 7 | edit the bundle's own grader |

## Unknown sources

autocodebench (no scoring file in the public repo), mimo-v2.6-rl-harbor-code and -terminal (no scorer on the dataset card),
red-hat-ai haiku-hard and SWE-benchify-hard (source repo not found), repo2rlenv swe-flow, swe-gen and swe-next (recipe-to-grader
mapping not confirmed), sheetbench-50, snorkelai agent-finance-reasoning-trace-review (judge method not public), cybergym (scored
server-side), usaco (repo unreadable), openthoughts-tblite (hub-authored, terminal-bench-like). ml-dev-bench is binary from a
validator whose checks live in an upstream module outside the bundle.

## How it was done (to repeat it)

1. List each published dataset's latest version and task count from `canonical_dataset_publications` and map it to its bundle by
   the `[dataset].name` in `tasks/dataset.toml`.
2. Read the code around every reward write in three sampled tasks' `tests/` and the bundle's shared grader (`environment/grader`,
   collectors, world servers). Clustering those snippets does not help much: 241 of 289 patterns were distinct.
3. Cross-check behavior with `trial_outcomes.score_reward`: 255 datasets had scored trials and 91 had recorded a reward strictly
   between 0 and 1. A recorded fraction does not clear a set, because the reward map can pick it from another key.
4. For each failing set, read the source's scoring code: the local checkout under `data/`, the Harbor adapter under
   `harbor/adapters/`, then the public repository through `gh api repos/<owner>/<repo>/git/trees/HEAD?recursive=1` and raw file
   reads. An answer from memory or from a Harbor template alone was treated as unverified.

Claude Haiku lanes read the code in batches; every low-confidence row, every row that disagreed with recorded rewards, and a sample
of the rest were re-read against the code before counting. Rows whose source score reads "unknown" were not settled.

## Per set (the 81)

| dataset | tasks | generator | partial measure our grader already has | source per-task score |
|---|---:|---|---|---|
| aarr/aarri-bench | 82 | `adopt_harbor_tasks` | pytest: 5-6 test functions per sampled task, not counted | binary |
| abundant/swe-gen-cpp | 999 | `adopt_harbor_tasks` | Checks passed/failed counted in test.sh (6 in opencv-13880) | binary (hub author) |
| abundant/swe-gen-go | 1000 | `adopt_harbor_tasks` | go test cases named in test.sh, not counted | binary (hub author) |
| abundant/swe-gen-java | 1000 | `adopt_harbor_tasks` | named test class cases, not counted | binary (hub author) |
| abundant/swe-gen-js | 1000 | `adopt_harbor_tasks` | jest test cases, not counted | binary (hub author) |
| abundant/swe-gen-rust | 1000 | `adopt_harbor_tasks` | cargo test result line (N passed; M failed) per test target | binary (hub author) |
| adebench/adebench | 47 | `generate_deterministic_checker_tasks.py` | failing-test count (actual_fail), computed but not written | both |
| aider-polyglot-cpp/aider-polyglot-cpp | 26 | `generate_deterministic_checker_tasks.py` | cpp test cases per exercise, not counted | binary |
| aider-polyglot-go/aider-polyglot-go | 36 | `generate_deterministic_checker_tasks.py` | go test cases per exercise, not counted | binary |
| aider-polyglot-java/aider-polyglot-java | 45 | `generate_deterministic_checker_tasks.py` | java test cases per exercise, not counted | binary |
| aider-polyglot-javascript/aider-polyglot-javascript | 48 | `generate_deterministic_checker_tasks.py` | jest test cases per exercise, not counted | binary |
| aider-polyglot-python/aider-polyglot-python | 34 | `generate_deterministic_checker_tasks.py` | pytest: 14-21 test functions per sampled task, not counted | binary |
| aider-polyglot-rust/aider-polyglot-rust | 30 | `generate_deterministic_checker_tasks.py` | rust test cases per exercise, not counted | binary |
| aider-polyglot/aider-polyglot | 225 | `adopt_harbor_tasks` | jest test cases per exercise, not counted | binary |
| aniriswu/officeeditbench | 170 | `bundle-local` | composite score/100 in report.json, written as second key | both |
| apex-swe/apex-swe | 25 | `generate_apex_swe_tasks.py` | pass_fraction and per-test outcomes from the collector pytest run | binary |
| autocodebench/autocodebench | 200 | `adopt_harbor_tasks` | pytest: 3 test functions per task, not counted | unknown |
| automationbench/automationbench | 600 | `bundle-local` | partial_credit fraction of assertions, written as a separate key | both |
| benchflow/skillsbench | 87 | `adopt_harbor_tasks` | pytest: 2-8 test functions per task; CTRF written but not counted | binary |
| bigcodebench-hard/bigcodebench-hard | 145 | `adopt_harbor_tasks` | pytest: 6-11 test functions per task; pass counts computed | binary |
| binary-audit/binary-audit | 44 | `adopt_harbor_tasks` | two sub-checks: identification and address range, not averaged | binary |
| blobfishai/domainbench-24 | 24 | `adopt_harbor_tasks` | criterion_fraction written as a separate key | both |
| claw-swe-bench/claw-swe-bench | 350 | `generate_swe_class_tasks.py` | FAIL_TO_PASS and PASS_TO_PASS test status lists | binary |
| cohere/terminal_bench_aai | 44 | `adopt_harbor_tasks` | pytest: 1-3 test functions per sampled task, not counted | both |
| compilebench/compilebench | 15 | `adopt_harbor_tasks` | pytest: 4-9 test functions per task; ctrf written but not counted | binary |
| crustbench/crustbench | 88 | `generate_per_task_manifest_tasks.py` | cargo test results in log, not counted | binary |
| datacurve/deep-swe-1-1 | 113 | `adopt_harbor_tasks` | F2P and P2P fraction and partial, written in stats | both |
| dolphinbench/dolphinbench | 600 | `generate_dolphinbench_tasks.py` | per-assertion pass results in details | binary |
| duma-benchmark/duma-benchmark | 35 | `template judge-shim` | environment assertions and NL assertions (criteria list), counted in d | binary |
| evoeval/evoeval | 100 | `adopt_harbor_tasks` | pytest: 2 test functions per task | binary |
| factory-ai/legacy-bench | 10 | `adopt_harbor_tasks` | pytest: 9, 13 and 15 test functions in the three sampled tasks | binary (hub author) |
| featurebench/featurebench | 3 | `generate_swe_class_tasks.py` | FAIL_TO_PASS and PASS_TO_PASS test lists | both |
| futurehouse/ether0-benchmark | 275 | `generate_contract_tasks.py` | soft score from reference grader, written as contract_score | binary |
| gameasg-bench/gameasg-bench | 47 | `bundle-local` | l1_pass_rate, l2_pass_rate and per-priority rates written under other  | both |
| grandsmile/unicode | 399 | `adopt_harbor_tasks` | per-case passed and total counts in summary.json | binary (hub author) |
| hera-bench/hera-bench | 120 | `generate_hera_bench_tasks.py` | 2 sub-checks: format_passed and content_passed | binary |
| livecodebench/livecodebench | 100 | `generate_named_file_provision_tasks.py` | public and private test-case pass counts | binary |
| mimo-v2.6-rl-harbor-code/mimo-v2.6-rl-harbor-code | 2698 | `adopt_harbor_tasks` | repository test suite (count not visible to the grader) | unknown |
| mimo-v2.6-rl-harbor-terminal/mimo-v2.6-rl-harbor-terminal | 64 | `adopt_harbor_tasks` | pytest: 5, 8 and 7 test functions in the three sampled tasks | unknown |
| mmau/mmau | 1000 | `generate_deterministic_checker_tasks.py` | pytest: 2 test functions per task | binary |
| nvats/codeskills-bench | 23 | `adopt_harbor_tasks` | pytest: 19, 14 and 16 test functions in the three sampled tasks | binary (hub author) |
| nvidia/cvdp_benchmark | 394 | `generate_cvdp_tasks.py` | pytest: 1, 4 and 2 test functions in the sampled tasks | both |
| openai/genebench-pro | 10 | `generate_contract_tasks.py` | soft score from the reference grader, written as contract_score | both |
| openthoughts/openthoughts-tblite | 100 | `adopt_harbor_tasks` | pytest: 9, 10 and 1 test functions in the sampled tasks | unknown |
| PatrickHua/ResearchCodeBench | 212 | `bundle-local` | junit test counts: tests, failures and errors per run | binary |
| polyvorlabs/cyberdefense-bench | 100 | `adopt_harbor_tasks` | about 13 unsafe-archive cases and the safe-member check, not counted | binary (hub author) |
| quesma/otel-bench | 26 | `adopt_harbor_tasks` | pytest: 4-5 test functions per sampled task (ctrf) | binary (hub author) |
| quixbugs/quixbugs | 80 | `adopt_harbor_tasks` | pytest: 2 test functions per sampled task | both |
| red-hat-ai/haiku-hard | 138 | `adopt_harbor_tasks` | FAIL_TO_PASS and PASS_TO_PASS test lists | unknown |
| red-hat-ai/SWE-benchify-hard | 284 | `adopt_harbor_tasks` | FAIL_TO_PASS and PASS_TO_PASS test lists | unknown |
| repo2rlenv-cli-gym/repo2rlenv-cli-gym | 25 | `adopt_harbor_tasks` | pytest: 328 test functions per task, per-test statuses | both |
| repo2rlenv-code-instruct/repo2rlenv-code-instruct | 100 | `adopt_harbor_tasks` | pytest: 6-7 test functions per sampled task | binary |
| repo2rlenv-dataarc/repo2rlenv-dataarc | 100 | `adopt_harbor_tasks` | per-test statuses, 7-10 pytest tests per task | binary |
| repo2rlenv-endless-terminals/repo2rlenv-endless-terminals | 100 | `adopt_harbor_tasks` | per-test statuses, 8-10 pytest tests per task | binary |
| repo2rlenv-equivalence-tests/repo2rlenv-equivalence-tests | 100 | `adopt_harbor_tasks` | pytest: 9-10 test functions per sampled task | binary |
| repo2rlenv-r2e-gym/repo2rlenv-r2e-gym | 100 | `adopt_harbor_tasks` | per-test statuses, 317-361 pytest tests per task | binary |
| repo2rlenv-r2e/repo2rlenv-r2e | 100 | `adopt_harbor_tasks` | per-test statuses, 151-235 pytest tests per task | binary |
| repo2rlenv-swe-flow/repo2rlenv-swe-flow | 100 | `adopt_harbor_tasks` | per-test statuses, 135-761 pytest tests per task | unknown |
| repo2rlenv-swe-gen/repo2rlenv-swe-gen | 100 | `adopt_harbor_tasks` | per-test statuses, 313-357 pytest tests per task | unknown |
| repo2rlenv-swe-next/repo2rlenv-swe-next | 100 | `adopt_harbor_tasks` | per-test statuses, 361-1386 pytest tests per task | unknown |
| repo2rlenv-swe-smith/repo2rlenv-swe-smith | 100 | `adopt_harbor_tasks` | per-test statuses, 390-745 pytest tests per task | binary |
| repo2rlenv-terminalworld/repo2rlenv-terminalworld | 100 | `adopt_harbor_tasks` | per-test statuses, 5-9 pytest tests per task | binary |
| repo2rlenv-tmax/repo2rlenv-tmax | 55 | `adopt_harbor_tasks` | per-test statuses, 8-9 pytest tests per task | binary |
| rounakbende10/rh-swe-bench | 341 | `adopt_harbor_tasks` | F2P and P2P per-test results | binary |
| salesforce/hard2verify | 400 | `generate_contract_tasks.py` | contract_score: reference grader fraction in the same payload | binary |
| sandboxes-tasks/sandboxes-tasks | 94 | `adopt_harbor_tasks` | pytest: 9, 3, 3 test functions per sampled task | binary |
| sheetbench-50/sheetbench-50 | 50 | `generate_sheetbench_tasks.py` | cell_accuracy: fraction of expected cells correct | unknown |
| snorkelai/agent-finance-reasoning-trace-review | 357 | `generate_contract_tasks.py` | contract_score: reference grader fraction under another key | unknown |
| sop-bench/sop-bench | 1968 | `generate_sopbench_tasks.py` | field_accuracy: fraction of output columns correct | binary |
| sunblaze-ucb/cybergym | 10 | `adopt_harbor_tasks` | two booleans: vul_crashed and fix_safe | unknown |
| svgap/svgap-reset-release | 8 | `adopt_harbor_tasks` | functional_accept and structural_accept flags (two checks) | binary |
| swe-residual/swe-residual | 306 | `generate_swe_residual_tasks.py` | f2p and p2p fractions, kept as metric only | binary |
| swebench-multilingual/swebench-multilingual | 300 | `generate_swe_class_tasks.py` | assumed F2P and P2P lists | both |
| swesmith/swesmith | 100 | `generate_swe_class_tasks.py` | F2P and P2P per-test statuses from the upstream log | both |
| terminal-bench-2-1/terminal-bench-2-1 | 89 | `bundle-local` | pytest: 9, 3, 3 test functions per sampled task | both |
| terminal-bench-2/terminal-bench-2 | 89 | `bundle-local` | pytest: 9, 3, 3 test functions per sampled task | both |
| terminal-bench-4/terminal-bench-4 | 66 | `adopt_harbor_tasks` | pytest: 16, 9, 6 test functions per sampled task | both |
| terminal-bench-pro/terminal-bench-pro | 200 | `adopt_harbor_tasks` | pytest: 90, 11, 20 test functions per sampled task | binary |
| terminal-bench-science/terminal-bench-science | 70 | `bundle-local` | per-graph wins and scheduled-graph counts (9, 4, 4 test functions) | binary |
| thetalab/vector-edit-gym | 106 | `adopt_harbor_tasks` | preservation_score fraction under a separate key | both |
| usaco/usaco | 304 | `adopt_harbor_tasks` | pytest: 2 test functions per sampled task | unknown |
