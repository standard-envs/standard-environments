# Open Code Review evals

Eval tasks that score [Open Code Review](https://github.com/davidbzyk/open-code-review) (OCR) on
this repository's own reviewed pull requests, so one benchmark compares models on reviews with known
answers. This folder has no `plugin.toml`: the app never loads it, it only holds evals.

Each task is a Harbor multi-step task. Every step is a fresh agent session with its own trajectory:

| Step | Who | What it does |
|---|---|---|
| `grouping` | the grouping agent | Answers the grouping request `ocr review` sends its model |
| `group-01` … `group-NN` | one reviewer per group | Reviews its group's files with OCR's delegate skill |
| `report` | the report step | Checks the merged comments and writes the report that is graded |

The grouping agent decides how many groups there are, during the trial. A task declares one
reviewer step per changed file, the most groups there can be, and a reviewer step past the last
group starts no agent. Only the `report` step is scored.

## Where things come from

- **The generator and OCR's skills** are in the fork, at the commit `source.toml` names. Nothing of
  the generator is copied here; `regenerate.py` fetches that commit and runs it.
- **A case** is a row in `cases.toml` naming one of the code-review team tasks under
  `../code-review/evals/team-tasks/`. Its snapshot, its known issues and its grader are copied as
  they are, so OCR and the review team are scored by the same judge on the same criteria. A case
  whose team task has an `-llm-judge` twin gets one too.
- **The tasks** under `evals/tasks/` are generated and never edited by hand.

The snapshots are this repository's source tree, so these tasks stay here and are never copied to
the public fork.

```bash
python3 packages/plugins/open-code-review/regenerate.py           # rewrite evals/tasks
python3 packages/plugins/open-code-review/regenerate.py --check   # fail when they differ from a fresh run
```

Both need git and Go on `PATH`. To add a case, add its row to `cases.toml` and regenerate. To take a
generator or skill change, move `commit` in `source.toml` and regenerate.

`se.toml` is the manifest the app reads when this repository is connected with manifest path
`packages/plugins/open-code-review/se.toml`. How a trial runs is in
[`okf/architectures/open-code-review-eval.md`](../../../okf/architectures/open-code-review-eval.md).
