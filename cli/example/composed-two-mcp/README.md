# composed-two-mcp — a task authored against a composed image

The end-to-end evidence for ticket 018. A contributor picked two MCP servers,
`ge-ingest image compose` built and certified an image from that selection, and
this task runs against it through plain `harbor run` — the same code path an apex
task takes: a pre-built image named by `docker_image`, a world uploaded from
`environment/`, a `stage` healthcheck barrier, a `collect` hook, and a separate
verifier grading the copied artifact.

## Historical setup

The catalog components and example composition spec used to build this image
have been retired, so the original composition command is no longer available.

## What a passing grade proves

Four criteria, each failing for a different reason:

| criterion | what its absence would mean |
|---|---|
| `app/answer.md` contains `forty-two` | the agent never ran, or answered from nowhere |
| `filesystem/brief.md` | Harbor did not upload `environment/`, or `ge-stage` did not move it — the failure a stray `environment/Dockerfile` causes silently |
| `.ge_state/clock/reads.log` | `ge-mcp clock` did not dispatch, or `ge-collect` missed its state root |
| `.ge_state/notes/notes.txt` | the same, for the second server |

The last two are the composition property. Neither directory is named anywhere
in the base image: `ge-roots` learned about them from the two layers the build
added, which is why `stage` and `collect` did the right thing without knowing
what was selected. Apex's `collect` hardcodes `/filesystem` and `/.apps_data`,
so the same task there would have graded against a snapshot missing both
servers' data — and would have graded it as a *pass*, because nothing checks.
