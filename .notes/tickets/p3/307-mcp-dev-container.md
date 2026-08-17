---
id: 307
title: In-platform MCP dev container — paste a GitHub URL, build against real staged data
spec: "D20, §8.4h steps 1-2, §5.4 stage 1, §8.4c"
depends_on: [012, 302, 305, 306]
estimate: L
---

## Context
§8.4h describes the on-ramp verbatim: "paste a GitHub URL, and the platform clones it into a
dev container built on the same base image the task will run on. The contributor develops
their MCP server *inside the environment it will serve*, calls its tools against real staged
data, and iterates without leaving the platform."

The argument for building it rather than telling people to publish to PyPI first is also in
the spec, and it is the venture thesis in miniature: "it closes the loop between needing a
capability and having one… It is also the mechanism by which the app catalog grows without us
writing every integration — the highest-leverage contribution type per §8.4, now with an
actual path."

Two stages are in scope here and the split matters. Stage 1 is dev: cloned, private, nothing
shared. Stage 2 is task-scoped: the server builds into *that task's* image and is declared in
its `[[environment.mcp_servers]]`, and **needs no review** — §5.4 is explicit that the blast
radius is one task the contributor already controls. Stage 3, promotion, is 303 and 304 and is
deliberately not reachable from here without them.

## Scope
In:
- **Clone-and-pin.** A pasted GitHub URL resolves to a commit SHA at clone time and is stored
  as `(repo_url, source_commit)` on an `mcp_intake` row at `scope = 'task_scoped'`,
  `review_state = 'task_scoped'` — the terminal legal state the schema already documents
  (`services/api/src/ge_api/db/tables/catalog.py:255`). A branch name is resolved once and
  never re-resolved; the pin is what makes the resulting image reproducible.
- **Dev container on the task's own base image** (D16/§5.3f), so the server is developed
  against the same filesystem, the same staged world, and the same toolchain it will serve.
  Runs inside 305's sandbox — this is unreviewed third-party code by design, and 305's spec
  gap 4 exists because §8.4h never says so.
- **Staged data is real.** The container runs the base image's `stage` verb against the task's
  `environment/` before the developer gets a prompt, so tool calls hit the world the task
  actually has rather than an empty tree. This is the whole difference between this and
  developing locally.
- **Exercise the tool surface interactively**: connect over stdio, list tools, call one with
  arguments, see the result, edit, restart the server. Hot reload of the server process
  without recreating the container.
- **Promote to task-scoped**, which is: add the server to the task's build spec (302), rebuild
  the image (018), and write the `[[environment.mcp_servers]]` entry. §8.4c is the reason this
  is cheap — the build spec is content-hashed, so adding a server to a selection rebuilds one
  layer and an identical selection elsewhere is a cache hit.
- **The path to review is one action, not a rewrite.** "Submit for catalog promotion" flips
  scope on an intake row that already carries the pin, and 303 scans exactly the commit that
  has been running task-scoped. No re-packaging step, which is what would make contributors
  skip it.

Not in:
- The security scan and promotion decision (303, 304).
- A hosted git remote, PR flow, or editor. The contributor's repo stays theirs; we clone it,
  we do not host it.
- Generating an MCP server for them. The coding agent in 308 can help write one — that is a
  different ticket and it composes with this one.

## Acceptance
```
uv run python -m ge_api.cli mcp dev --task <id> --repo https://github.com/<org>/<repo>
```
creates a sandboxed dev container on the task's base image, clones at a resolved SHA, prints
the pin, and drops into a session. Inside it,

```
ge-mcp-dev list-tools
ge-mcp-dev call <tool> --args '{"...": "..."}'
```
enumerate and exercise the server against staged data.

```
uv run python -m ge_api.cli mcp attach --task <id> --intake <intake_id>
```
adds the server to the task's build spec, and a subsequent `harbor run` on that task shows the
agent calling the new tool — the end-to-end proof that stage 2 works, using the same
in-container stdio path verified in `docs/spike/a3-mcp/`.

```
uv run pytest services/api/tests/test_mcp_dev.py -q
```
passes, including: a pasted branch URL is stored as a SHA, not a branch; a task-scoped intake
never appears in another user's app selector (301, 302); attaching an intake to a task the
caller does not own is refused; a dev container is destroyed on idle timeout and leaves the
intake row intact.

## Spec gap
§8.4h describes a single-server flow and does not say what a contributor does when the server
they need has **dependencies on the base image** — a Python version, a system package, a
running database. Task-scoped inclusion builds into the task's image, so the answer is
probably "declare them in the build spec alongside the MCP component" (018 already models
"declared system packages"), but the spec never connects the two. Worth a sentence in §8.4h.

Second, smaller: §8.4h says the dev container is built "on the same base image the task will
run on", which presumes a task already exists. Building a server *before* choosing a task —
plausibly the common case for someone whose motivation is the integration, not the task —
has no described path. Proposal: default to `ge-minimal` when no task is named, and require a
task before promotion to task-scoped.

## Notes
- `McpIntake`'s docstring already argues why `task_scoped` is terminal and legal rather than an
  unreviewed backlog item (`catalog.py:256-270`). The UI must reflect that: a task-scoped
  server is not "pending review", it is finished unless the author wants more.
- The unique constraint on `(repo_url, source_commit, scope)` (`catalog.py:284`) means two
  tasks using the same server at the same commit share one task-scoped intake row. Decide
  explicitly whether that is per-task or per-commit before writing the attach path.
- Verified reference for a working in-container stdio server: `docs/spike/a3-mcp/task.toml`
  and its `environment/`.
