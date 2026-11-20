# code-review plugin

The pull-request review team general-environments runs on itself, and the evals that measure it.
`.github/workflows/code-review.yml` runs this folder as its action, so a pull request that edits a
prompt here is reviewed by the edited prompts.

| Path | What it is |
| --- | --- |
| `action.yml`, `run-review.sh` | The CI entry: reviews one pull request and posts the findings (`ACTION.md`) |
| `src/plugin/skills/` | The prompts: one skill per reviewer, the orchestrator and the validator |
| `src/review_core/` | Aggregator, launcher and contracts the skills and CI share |
| `evals/team-tasks/<case>/` | Generated: one multi-step Harbor task per case, the review team graded by a rubric judge |
| `evals/team-tasks/<case>-llm-judge/` | Generated: the same task for each case in `[llm_judge]`, graded on four weighted 1-5 scales instead of recall |
| `generator/` | Writes `evals/`: `generate.py`, `bundle.toml`, the task templates, and one folder per case under `cases/` |
| `se.toml` | What the platform reads: the generate command, the output folder, the digest and the prompts |
| `tests/` | The generator's tests, and the check that the committed evals are current |

## Changing a prompt

A copy in another repository (made by general-environments' `scripts/copy-review-plugins.sh`)
leaves out `generator/`, `evals/` and `tests/`, so prompts change in general-environments and are
copied again. There, edit the skill under `src/plugin/skills/`, then regenerate, so each task's baked copy of the
skills matches:

    python3 packages/plugins/code-review/generator/generate.py

A second run changes nothing. `tests/test_generator.py` fails when the committed evals differ from
a fresh regeneration, so a prompt edit that skipped this step is red before it is pushed. The
app's prompt editor writes the same file to every path under `[prompts].mirrors` in `se.toml`.

## Adding a case

Run the `code-review-eval-builder` skill (`.claude/skills/`) with a reviewed, merged pull request.
It mines the accepted review findings with code_review_private's miner, shows them to you, and
writes the case here and in each repository that should hold it (`generator/add_case.py`;
`generator/sources.toml` names the source repositories). A plugin's own tools live under
`.claude/skills/<plugin>-<tool>/`, never in `src/plugin/skills/`, which is baked into every task.

A case is a folder under `generator/cases/<slug>/`: `case.toml` (the pull request, its set, and its
base and head commits), `golden.json` (the accepted review comments it is graded against) and
`intent.md` (what the change is for, never what is wrong with it). The first generation exports
the two commits from this repository's history, less `generator/exclude.txt`; from then on the
committed `repo.tar.gz` is the case's frozen input.

## Running a task

    harbor run -y -p packages/plugins/code-review/evals/team-tasks/<case> -a oracle
    harbor run -y -p <task> -a codex -m <model> --ae CODEX_AUTH_JSON_PATH=$HOME/.codex/auth.json

`REWARDKIT_JUDGE` and `REWARDKIT_MODEL` pick the judge; choose a model family other than the
reviewers'. The Oracle scores 1.0 and the nop agent 0.0 on every case.

The upstream copy is `davidbzyk/code_review` (the action and skills) and `code_review_private`
(where these evals were first built); this folder is now the one general-environments maintains.
