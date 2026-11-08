# In-app plugins

Each folder here with a `plugin.toml` is one plugin the app ships; `code-review/` has none, because it is
the pull-request review action and its evals, which the app never loads. A run plugin runs as one Cloud Run job execution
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
- `[[roles]]` rows (optional, one-shot plugins only): each is a name and the `harnesses` it allows (none
  listed means any harness that runs plugins). Each role is picked separately in Settings → Plugins and
  gets its own gateway key in a run; the first role's CLI runs the plugin. A plugin with none has one
  pick, as before. A second plugin's roles are manifest rows, not code.
- `[trigger]` (optional, one-shot plugins that read `event` targets): `subscription` names the
  Pub/Sub subscription's base, which a deployment pulls as `<subscription>-<deployment>`, and
  `intake = "<package folder>:<function>"` names a function in a package inside the plugin folder that
  turns a notice into verified events (`ge_core.plugin_trigger`). Each event starts one run as the
  admin who saved the plugin's settings; the worker's consumer is `ge_worker.plugin_triggers`.
  `alert-triage/` holds only its intake so far, which is why it has no `plugin.toml` yet.
- `src/`: the plugin itself; its skills sit in `src/plugin/skills/`, as in `code-review/`.
- `tests/`: the plugin's tests.
- `evals/`: eval tasks for the plugin.

Agent, model, credential and who may launch are admin settings stored in the app, not here.
