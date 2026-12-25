# In-app plugins

Each folder here with a `plugin.toml` is one plugin the app ships. A run plugin runs as one Cloud Run job execution
(`ge_core.adapters.cloud_run_jobs`, started by `services/worker/src/ge_worker/plugin_runs.py`), and a
conversational one holds chats instead (2026-11-02: `task-qa` and `benchmark-builder` are the
conversational plugins, `conversational = true` in their `plugin.toml`). The app reads
`<name>/plugin.toml` (`ge_core.run_plugins`); a second plugin is a new folder, not a code change.

- `plugin.toml`: name, version, accepted analysis targets, the skill folder the agent installs,
  where inputs are staged, and which output files make the report. A plugin with
  `conversational = true` holds chats instead of runs, so it needs only its name, title, version,
  description, skill and timeout; its `[conversation]` table lists the broker operations its
  agent may call (`ge_core.conversation_tools.OPERATIONS`), describes them, and says whether it
  shows evidence; `task-qa/` and `benchmark-builder/` are the two examples.
- `external = true`: the plugin runs outside the app, and the app only holds its card. It needs its
  name, title, version, description and exactly one `[[roles]]` row, and names nothing a run in the
  app reads (no skill, targets, inputs, report, step or trigger). Its card offers Admins only and Off,
  and `POST /settings/plugins/<name>/order` hands the saved pick to its runner
  (`okf/architectures/run-analysis-plugin.md`, External plugins). `code-review/` and
  `open-code-review/` are such plugins: the pull-request reviews GitHub Actions runs.
- `own_picks = true`, beside `external = true`: each person's jobs run on their own pick at every launch
  level, and on their defaults with none saved. Such a plugin may have several roles, offers Everyone
  too, and has no order. `workflow-refinement/` and `eval-creator/` are the two, run by the refinement
  service (`okf/adrs/adr-0092-refinement-job-admission.md`, decision 16).
- `[[roles]]` rows (optional, one-shot plugins only): each is a name and the `harnesses` it allows (none
  listed means any harness that runs plugins). Each role is picked separately in Settings → Plugins and
  gets its own gateway key in a run, and a run runs the roles in order, each in a HOME of its own. A
  role after the first may name `prompt_file`, a path in the previous role's report folder: it runs only
  if that role wrote the file, the file's text is its prompt, and a role not asked for ends the chain.
  A plugin with none has one pick, as before. A second plugin's roles are manifest rows, not code.
- `[step]` (optional, one-shot plugins): `before` and/or `after`, each
  `"<package folder>:<function>"` in the plugin folder (`ge_core.plugin_step`). They are trusted code
  shipped in this repo, run in the job outside the agents' sandbox. `before(ctx)` returns the files to put
  in each role's HOME, by role name; `after(ctx, outcome)` runs once the roles have ended, pass or fail, and
  reads each role's report folder. Neither is given a role's key, and an exception in either fails the run.
- `[trigger]` (optional, one-shot plugins that read `event` targets): `subscription` names the
  Pub/Sub subscription's base, which a deployment pulls as `<subscription>-<deployment>`, and
  `intake = "<package folder>:<function>"` names a function in a package inside the plugin folder that
  turns a notice into verified events (`ge_core.plugin_trigger`). Each event starts one run as the
  admin who saved the plugin's settings; the worker's consumer is `ge_worker.plugin_triggers`.
  `alert-triage/` is the example: its intake turns a Gmail notice into an alert event.
- `src/`: the plugin itself; its skills sit in `src/plugin/skills/`, as in `code-review/`.
- `tests/`: the plugin's tests.
- `evals/`: eval tasks for the plugin.

Who may launch is an admin setting stored in the app, not here, for run and conversational plugins
alike (2026-11-12): on Everyone each user saves their own agent, model and credential, and on Admins
only the card's shared pick is used, unless the plugin has `own_picks`.
