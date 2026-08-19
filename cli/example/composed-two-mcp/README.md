# composed-two-mcp — a task authored against a composed image

The end-to-end evidence for ticket 018. A contributor picked two MCP servers,
`ge-ingest image compose` built and certified an image from that selection, and
this task runs against it through plain `harbor run` — the same code path an apex
task takes: a pre-built image named by `docker_image`, a world uploaded from
`environment/`, a `stage` healthcheck barrier, a `collect` hook, and a separate
verifier grading the copied artifact.

## Running it

```
docker build -t ge-minimal:0.1.0 -f images/minimal/Dockerfile images/minimal
docker build -t ge-verifier:0.3.0 -f images/verifier/Dockerfile .
uv run python -m ge_api.cli image compose \
    --spec services/api/tests/data/image_specs/two-mcp.toml --no-record
uv run ge run --task cli/example/composed-two-mcp --agent oracle
```

`compose` prints the tag it built. **`[environment].docker_image` below is that
tag, and it is a content address**: rebuild `ge-minimal` or edit either
component and the build-spec digest moves, so the line has to be updated from
whatever `compose` last printed. That is the pin working, not a defect — a task
that named a floating tag would be a task whose environment could change under
it.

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
