# ge-cli-core

The contracts the `se` CLI shares with the general-environments platform, so a task
checked on a laptop and on the server is checked by one definition. It imports only the
standard library.

- `ge_cli_core.task_layout`: a task's shared paths, step names and step files, and bundle limits.
- `ge_cli_core.trace_layout`: the layout check for an uploaded group of native traces.
- `ge_cli_core.credential_channel`: the validated wire contract for one Harbor credential role.
- `ge_cli_core.harbor.scoring`: what the main score of a trial means.
- `ge_cli_core.harbor.pin`: the pinned Harbor, read from the installed metadata.

`ge-core` depends on this package, and the platform imports these modules from here.
`packages/ge-cli-core/tests/test_boundary.py` fails if a module here imports anything
outside the standard library. Background is in `okf/adrs/adr-0030-cli-pypi-packaging.md`.
