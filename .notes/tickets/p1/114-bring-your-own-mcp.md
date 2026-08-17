---
id: 114
title: Bring your own MCP server — private to your own tasks, no review
spec: "§5.4 stage 1, §8.4h, §8.4c, D20"
depends_on: [113]
estimate: M
---

## Context
The catalog will never have every tool. A domain expert whose work depends on a niche system
cannot author a task about it until they can bring that tool themselves — which makes this
the other half of "you cannot author a task unless you have your tools."

§5.4 already settles the policy and it is unusually clean: **task-scoped inclusion needs no
review.** "The repo is pinned to a commit, built into *that task's* image, and declared in
its `[[environment.mcp_servers]]`. It runs only inside that task's agent container, under the
task's network policy. No review needed — the blast radius is one task the contributor
already controls, and the image is reproducible from the pin." §8.4h extends the same
reasoning to a second private tier: after review a server may go to the community catalog
**or stay private**, "usable across that author's own tasks, invisible to others."

Review is the price of becoming available to *everyone else*, and that promotion path stays
P3. This ticket builds only the tiers that need no review.

**Again, the data model exists.** `McpIntake`
(`services/api/src/ge_api/db/tables/catalog.py:255`) has `repo_url`, `source_commit`,
`scope` (`task_scoped` | `catalog`), `task_id`, a `SecurityReviewState` defaulting to
`TASK_SCOPED`, the full §5.4 review checklist one column per check, and a constraint that an
approved intake must point at an image we rebuilt (`approved_intake_has_signed_image`). Its
docstring is explicit that `task_scoped` is "a terminal, legal state — not an unreviewed
backlog item." Nothing writes to it.

## Scope
In:
- Paste a GitHub URL, get a pinned MCP server. Resolve the ref to an immutable commit SHA at
  intake — §5.4's reproducibility guarantee is the pin, and accepting a branch name would
  quietly discard it. Record an `McpIntake` row with `scope = task_scoped` and the task it
  belongs to.
- The pinned repo becomes a component of that task's 018 build spec, exactly like a catalog
  app: it contributes install lines and an `[[environment.mcp_servers]]` entry, and it changes
  the build-spec digest so the image is rebuilt rather than served from a cache keyed on a
  selection that no longer describes it. §8.4c: "a contributed MCP server can reach a task
  *before* it has cleared catalog promotion, because task-scoped inclusion is already the
  reviewed-free tier."
- **The private-across-my-own-tasks tier** (§8.4h step 4, the "stay private" branch): a server
  the author can reuse in their other tasks without it becoming visible to anyone else. Same
  visibility model as tasks (D17) applied to components — §8.4h calls this "one mental model
  for everything a contributor makes." Enforced in the query layer, like task visibility (007).
- Blast-radius enforcement, because it is what makes no-review defensible:
  - a task-scoped server is usable only in tasks whose contributor is its submitter, checked
    server-side and not merely filtered in the UI;
  - it runs under the task's network policy, and the default for a contributed server is the
    task's allowlist rather than `public` — Harbor supports per-phase `network_mode` with host
    patterns (§1.4) and this is the place to use it;
  - a trial whose image contains a task-scoped server is marked as such, so a reviewer later
    sees that unreviewed third-party code was in the container.
- Credentials via `${VAR}` host indirection, per §5.4: "task-scoped servers read them from
  `[verifier.env]`/agent env using `${VAR}` host indirection, so keys never enter task
  source." Reuse 101's vault; the key is injected per run and never written into the bundle
  or the image.
- Submission-time flagging, not blocking: a task depending on a task-scoped server is
  submittable and the reviewer sees the dependency and its pin. §5.4 also says a task whose
  grading depends on a live third-party API is "inherently less reproducible — flag them at
  submission and prefer replayed or self-hosted equivalents." Flag, do not refuse.

Not in:
- **Security review and community promotion — stays P3.** The `McpIntake` checklist columns
  stay unwritten by this ticket, `scope = 'catalog'` is never set by it, and no contributor-
  supplied binary is ever promoted. The constraint that enforces the last part is already in
  the schema.
- **The `scope = 'catalog'` write path.** `mcp_intake` has two writers across two waves and
  the split is by scope, not by table: this ticket owns `task_scoped` (and the private
  cross-task state it adds), P2's 203 owns the promotion *submission* into `scope = 'catalog'`
  as one of the four component kinds it publishes, and P3 owns the review-decision columns and
  the signed rebuild. Neither wave adds a constraint to this table without telling the other —
  `approved_intake_has_signed_image` and the `(repo_url, source_commit, scope)` unique key are
  the shared invariants, and both already exist.
- The in-platform dev container for building an MCP server interactively (§8.4h step 1 —
  clone into a dev container on the task's base image, hot-reload, exercise tools). That is
  the same ringfenced-container machinery as D22's agent-assisted authoring, which §8.4j
  sequences P2+. This ticket takes a server that already exists in a repo.
- Writing MCP servers for catalog apps that lack one (115).

## Acceptance
```
uv run pytest services/api/tests/test_mcp_intake.py -q
```
passes, including:
- `test_branch_ref_is_resolved_to_a_commit` — submitting `main` stores a 40-character SHA,
  and re-submitting the same repo at a later commit is a distinct intake row (the unique
  constraint on `(repo_url, source_commit, scope)` already expects this).
- `test_task_scoped_server_is_usable_only_by_its_submitter` — another contributor referencing
  the intake id gets 404, not 403.
- `test_task_scoped_never_sets_a_review_state_beyond_task_scoped` — asserts the P1/P3
  boundary in code, so a later ticket cannot quietly widen this path into promotion.
- `test_private_server_is_reusable_across_the_authors_own_tasks` — and invisible in another
  user's selector.
- `test_intake_changes_the_build_spec_digest` — adding a contributed server to a selection
  produces a different image than the catalog-only selection, so a stale cached image can
  never serve a task that now includes third-party code.
- `test_credentials_are_not_written_into_the_bundle` — a server declaring a credential yields
  `${VAR}` indirection in `task.toml` and no secret anywhere in the bundle bytes. Assert
  against the packed bundle, not against the model.

```
uv run pytest services/api/tests/test_review_pipeline.py -q -k contributed
```
includes `test_reviewer_sees_task_scoped_dependencies` — a submitted task carrying a
contributed server surfaces the repo URL and pin in the review payload.

Manual: point the intake at a small real MCP server repo, select it into a task alongside a
catalog app, compose the image (018), and confirm the agent can call its tools and read the
files it wrote with ordinary shell tools (D9, verified in the spike at `docs/spike/a3-mcp/`).

## Notes
- `McpIntake`: `services/api/src/ge_api/db/tables/catalog.py:255`. Read the docstring before
  designing anything — it already argues why `task_scoped` is terminal and legal, and why
  each review step is its own column. It also notes `ge_core` has no model for this record,
  which is a small gap this ticket closes on the write side.
- The existing review route `POST /catalog/apps/{id}/review`
  (`services/api/src/ge_api/routers/catalog.py:178`) is the **P3** promotion path. This ticket
  adds no route that can reach it.
- Network policy is per-phase in Harbor (`public` / `no-network` / `allowlist` with host
  patterns), settable separately for environment, agent, and verifier — see §1.4 and §5.3.
- Build spec and content-addressed image: P0 018, which digests the canonical serialization of
  the spec. A git-SHA-pinned component slots in beside a registry component version there;
  018's scope line already anticipates it ("each pinned to a registry component version or a
  git SHA").
- §5.3a: pin `mcp>=1.9,<2` or port — SDK 2.0.0 removed `FastMCP`. A contributed server built
  against the old API will fail at run time and the error is not obvious.

## Spec gap
§8.4h describes four tiers (dev container → task-scoped → security review → publish decision)
and the private branch of tier 4 is the one this ticket implements — but **the spec never says
how a private-across-my-tasks server is stored**. `McpIntake.scope` has exactly two values,
`task_scoped` and `catalog`, and `task_scoped` is constrained to carry a `task_id`. So a
server private to an author but shared across their tasks has no representable state today.
This ticket adds one; the alternative reading is that §8.4h intends review before *any*
cross-task reuse, which would be a materially different (and stricter) product and should be
settled rather than inferred.
