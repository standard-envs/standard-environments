# Evals

Eval tasks for this plugin, one Harbor task folder each under `tasks/`, generated from the cases in
`generator/cases/` by `generator/generate.py`; never edit a task by hand. Each task runs the shipped
skill against a sidecar that serves the `ge` tool over a frozen catalog and plays the user from a hidden
brief. `okf/architectures/benchmark-builder-evals.md` describes the whole flow.

- **Add a case**: a folder under `generator/cases/` holding a `case.toml`: the goal, the user's opening,
  persona and hidden brief, the size they want, and the constraints the grader checks. A `[fault]` table
  makes the world refuse a pick, edit the page, or plant an order in task text. Then bump `version` in
  `generator/bundle.toml` and regenerate.
- **Refresh the catalog**: `generator/snapshot.py` freezes a sample of each benchmark through the app's
  own reads, stores it in the content store and rewrites `generator/snapshot.cas.toml`; regenerate after.
  Set `per_benchmark` in `bundle.toml` to change the sample.
- **Improve the skill**: edit it in the Prompts tab or under `src/plugin/skills`, bump its version and
  this dataset's, run the dataset on the platform, and compare the run groups on its Analyze board.
