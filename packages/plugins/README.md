# In-app plugins

Each folder here is one plugin the app ships and runs as an ordinary Harbor run. The app reads
`<name>/plugin.toml` (`ge_core.run_plugins`); a second plugin is a new folder, not a code change.

- `plugin.toml`: name, version, accepted analysis targets, the skill folder the agent installs,
  where inputs are staged, and which output files make the report.
- `src/`: the plugin itself; its skills sit in `src/plugin/skills/`, as in `code-review/`.
- `tests/`: the plugin's tests.
- `evals/`: eval tasks for the plugin.

Agent, model, credential and who may launch are admin settings stored in the app, not here.
