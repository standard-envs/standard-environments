# `catalog/mcp` — the MCP selector's components

One directory per selectable MCP server (R4: "chosen from a selector or added by GitHub
address"). Each carries its own `component.toml` build recipe, and the composed-image
builder (ticket 018) turns a selection of these into a container image.

## Why a directory and not a table

`registry_components` has no MCP rows and nothing publishes them; `mcp_intake` records a
repo URL and a commit but no build recipe — no install command, no entry point, no
environment, no state roots. Something had to be the source of truth for *how to build one*,
and a directory is the one form that is reviewable in a pull request, pinnable by a content
digest over its tree, and identical in shape to what a GitHub-sourced component looks like
once it is cloned. One descriptor format serves both paths, which is what keeps the builder
from growing two.

## The descriptor

```toml
name = "clock"                       # the `mcp <name>` token, and the directory
version = "0.1.0"                    # pinned in a build spec as `version = "0.1.0"`
description = "..."

run = "python3 -u server.py"         # rendered into /opt/ge/mcp/<name>/run
roots = ["/.ge_state/clock"]         # state roots `stage` and `collect` must cover
system_packages = []                 # apt packages, unioned into one pre-MCP layer
install = []                         # extra RUN lines inside this MCP's own layer

[env]                                # rendered into /opt/ge/mcp/<name>/env
CLOCK_STATE_ROOT = "/.ge_state/clock"
```

`run`, `env`, and `roots` are **generated** into the image by the builder rather than shipped
as files, so a component vendored here and a repository cloned from GitHub need to agree on
nothing but `component.toml`.

`roots` is the field that keeps `stage` and `collect` independent of the selection: `ge-roots`
unions every installed server's roots, so adding an MCP with a new state root cannot produce a
task that grades against a snapshot missing that server's data.

## The two components here

`clock` and `notes` are small, real MCP servers — a genuine JSON-RPC `initialize` handshake
over stdio, and state written under their declared roots. Real rather than stubs because the
contract checker probes every advertised server with a real handshake, and a component that
could not answer one would make the whole certification ceremonial.

They are also deliberately *small*. The apex image carries eleven MCP servers in 8.9 GB of
per-server virtualenvs, most of it the same development tooling duplicated eleven times by
`uv sync --all-extras`. A component that needs a virtualenv per server is a component that has
absorbed something that belongs in the base.
