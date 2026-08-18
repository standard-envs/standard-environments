# ge-minimal

The reference implementation of the five-verb environment contract (SPEC D16 /
§5.3f), and the proof that the contract "degrades cleanly to almost-nothing"
rather than being apex-shaped by accident.

```
docker build -t ge-minimal:0.1.0 -f images/minimal/Dockerfile images/minimal
uv run python -m ge_api.cli image check ge-minimal:0.1.0
```

47 MB, against `apex-agents-env:0.2.0`'s 5.42 GB. Both are certified by the same
code path; one of them passes.

## The five verbs

| Verb | File | What it must do |
|---|---|---|
| `entrypoint` | `runtime/ge-entrypoint` | Create the state roots, then `exec "$@"`. Never fork-and-wait: a shell at PID 1 does not forward signals. |
| `stage` | `runtime/ge-stage` | Move the uploaded world into the state roots. **Exits non-zero until it is done** — Harbor polls this as the healthcheck, and that non-zero exit is the only thing holding the agent back. |
| `mcp <name>` | `runtime/ge-mcp` | Launch one MCP server over stdio. Harbor's `[[environment.mcp_servers]]` carries only `command` and `args`, so the `cwd` and `env` have to come from inside the image. |
| `collect` | `runtime/ge-collect` | Write **one** archive, and verify it wrote one. |
| `import` *(optional)* | `runtime/ge-import` | Fetch a world from a URL, writing a ready/failed sentinel. |

Plus `runtime/ge-roots`, which is not a verb — it is the helper that lets
`stage` and `collect` stay independent of which MCP servers are installed.

## Two things here are deliberate departures from apex

**`collect` checks its own output.** `apex-collect` discards `tar`'s status,
sends its stderr to `/dev/null`, and ends on an `echo`. Given a path it cannot
write it prints `collected  to /nonexistent/dir/x.tgz` and exits 0 having
created no file — and the verifier downstream reads that as a successful
snapshot and grades an empty artifact. Every check after the `tar` call in
`ge-collect` exists because of that.

**MCP dispatch is drop-in, not a `case` statement.** `apex-mcp` is one bash
`case` in a base layer carrying each server's package directory and environment
variables, so adding a twelfth MCP edits a base-layer file and invalidates every
layer above it. Here a server is a directory:

```
/opt/ge/mcp/<name>/run     executable; exec's the server, stdio in and out
/opt/ge/mcp/<name>/env     optional KEY=value lines, sourced before exec
/opt/ge/mcp/<name>/roots   optional; state roots stage and collect must cover
```

`ge-roots` globs those `roots` files, which is why `stage` and `collect` never
name a directory a particular MCP introduced. Apex's versions hardcode
`/filesystem` and `/.apps_data` in both scripts — add an MCP with a new state
root there and you get a task graded against a snapshot silently missing that
MCP's data. This layout is what ticket 018's composed-image builder drops into.

## The `echo` MCP server

`mcp/echo/` is a ~120-line stdio JSON-RPC server with no dependencies. It exists
so the contract checker's `mcp` probe exercises a real `initialize` handshake
instead of only the dispatcher — "the process did not exit non-zero" passes a
server that starts and then deadlocks, which is exactly the flaky-race class the
contract is meant to catch. It writes through to `/.ge_state/echo` so `stage`
and `collect` have something of its to carry.

## The manifest

`/etc/ge-contract.json` is how the image says where its verbs live. Without it,
"the executables exist on `PATH`" is unimplementable as a check: §5.3f renames
the verbs per image family and every `task.toml` names them by absolute path, so
something has to say which path. It is also what the workbench will read to
generate `task.toml` mechanically rather than per image.

An image without one is still certifiable — the checker falls back to finding a
complete `<prefix>-{entrypoint,stage,mcp,collect}` family on `PATH`, which is
what certifies apex, an imported image nobody is going to rebuild.
