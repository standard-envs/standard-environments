# Evals

Eval tasks for this plugin, one Harbor task folder each under `tasks/`, generated from the cases in
`generator/cases/` by `generator/generate.py`; never edit a task by hand. Each case is one recorded
GE Analyze analysis, or a set of named jobs keyed by hand (`generator/snapshot.py --jobs`), and each task is multi-step: one step per agent the
skill's plan names for the case's inputs, the last step's report graded on `generator/rubric/criteria.toml`
plus the case's own rows. `okf/architectures/run-analysis-evals.md` describes the whole flow.

- **Add a case** from an analysis with room for improvement: the project skill
  `.claude/skills/run-analysis-eval-builder` (snapshot, the owner's notes as rows, baseline, regenerate).
- **Shrink a round case**: `generator/snapshot.py --trim generator/cases/<slug> --keep <n>` keeps n of
  the round's members, each primary capability in turn, and records the new pointer, scan and plan;
  `ra-2f4c470b` keeps 10 of 240.
- **Baseline**: `generator/score.py --analysis <id> --case generator/cases/<slug> --judge claude-code
  --model claude-sonnet-5-5 --work ~/.cache/run-analysis-evals/scores` writes the case's `baseline.json`.
  A change to the shared rubric or a case's own rows re-grades the affected baselines the same way,
  in the change that makes it, since later trials are read against them.
- **Improve the skill**: bump its version and this dataset's (`generator/bundle.toml`), run the dataset
  on the platform about three times, and read each case against its baseline.
