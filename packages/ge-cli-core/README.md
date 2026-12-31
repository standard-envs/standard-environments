# standardenvs-core

The contracts the `se` CLI shares with the Standard Environments platform, so a task
checked on a laptop and on the server is checked by one definition.

- `ge_cli_core.task_layout`: a task's shared paths, step names and step files, and bundle limits.
- `ge_cli_core.trace_layout`: the layout check for an uploaded group of native traces.
- `ge_cli_core.credential_channel`: the validated wire contract for one Harbor credential role.
- `ge_cli_core.harbor.scoring`: what the main score of a trial means.
- `ge_cli_core.harbor.seat_scores`: the score a grader gave each seat of a team, and the rewards left for the team.
- `ge_cli_core.harbor.pin`: the pinned Harbor, read from the installed metadata, and
  `PinNotDeclared` where `ge-core`, which declares it, is not installed.
- `ge_cli_core.task_path`: the `Path` calls a task reader makes, and the error for a file over its cap.
- `ge_cli_core.gate`: the validity gate's rungs, errors and outcomes.
- `ge_cli_core.harbor.safe_read`, `reward_errors`, `task_instruction`, `scaffold` and `errors`:
  confined trial-output reads, reward outcomes, a task's instruction, the authoring scaffold,
  and why a gate rung could not answer.
- `ge_cli_core.scrubber`, `scrub_cuts`, `linear_shapes` and `file_scrub`: credential masking for
  text, streams and stored run files.
- `ge_cli_core.secret_scan` and `bounded_tar`: the credential checks on files about to be stored.
- `sensitive-key-policy.json` and `secret-filename-policy.json`: the credential shapes, key
  names and file names both of those read, shared with the web app.
- `ge_cli_core.models.credential` and `ge_cli_core.gateway_protocol`: provider and
  credential identifiers, environment names, and gateway wire protocols.
- `ge_cli_core.models.job_env`, `model_providers`, `model_shapes`,
  `platform_gateway_providers`, `provider_upstreams` and `ge_cli_core.harbor.agy_models`:
  provider registry, model aliases, launch selectors and upstream routes.
- `ge_cli_core.human_review`, `harness_package` and `repo_manifest`: human-review settings,
  harness and MCP source packages, and the repository manifest, `se.toml`.
- `ge_cli_core.harbor.publishable_files`: the files `se push` uploads, chosen by the pinned
  Harbor publisher's rules without importing Harbor.
- `ge_cli_core.native_projection_registry` and the `*_projection` modules: turn a CLI's log lines
  into ATIF steps, with no Harbor or ge-core installed. `harness_shapes` holds the shape rows and
  `live_models` the live step models. `claude_code_projection.project_claude_session` reads a
  Claude Code session file in pieces.
- `ge_cli_core.workflow_names`: the rule for a workflow lane's name, shared by `se` and the API.

`ge-core` and `standardenvs` depend on this package, and the platform imports these modules from
here. Its runtime dependencies are `packaging`, `pathspec`, `pydantic` and `regex`.
A boundary test checks that modules import only these dependencies and the standard library.
