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
- **A new `visibility` column, not a third value on `scope`.** Reconciled with P2's 203; this
  ticket defines the enum in `ge_core.models.catalog` (alongside `McpTransport`,
  `SecurityReviewState`, `ComponentKind`) since it lands first, and 203 imports it for the
  identically-named column on `registry_components`. One vocabulary, two lifecycles —
  `mcp_intake` carries the pre-publication one, `registry_components` the post-publication one.

  `ComponentVisibility = task_scoped | private | community`. The reason it is not a `scope`
  value is that `scope` is the §5.4 *intake* vocabulary — what was asked for, stage 1 or stage
  2 — while visibility is a property of the resulting thing: who can see it. Overloading one
  column breaks two constraints that already exist and that P3 depends on:
  `task_scoped_intake_has_task` (`catalog.py:274`) assumes `scope = 'task_scoped'` implies a
  `task_id`, which the private tier has none of, so a third scope value would force that check
  to be loosened for the very case it was written to guarantee; and
  `UniqueConstraint(repo_url, source_commit, scope)` (`catalog.py:284`) would silently change
  meaning from two rows per repo+commit to three. **`scope` stays two-valued and its
  constraints are untouched by this ticket.**

  Two rules on the new column, lifted from D17 so components and tasks behave alike: the
  default is the **narrowest** value, and `community` is settable **only as a review
  outcome, never as a user toggle** — the same rule 007 enforces for `benchmark`/`listed` on
  tasks. P1 never sets `community`; that is the P3 promotion path.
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
- **The `scope = 'catalog'` write path.** `mcp_intake` has writers in three waves and the
  split is by scope, not by table: this ticket owns `scope = 'task_scoped'`, P2's 203 owns the
  promotion *submission* into `scope = 'catalog'` as one of the four component kinds it
  publishes, and P3 owns the review-decision columns and the signed rebuild. Neither wave
  changes this table's constraints without telling the other — `task_scoped_intake_has_task`,
  `approved_intake_has_signed_image`, and the `(repo_url, source_commit, scope)` unique key
  are the shared invariants, and all three already exist. 203 carries
  `test_mcp_intake_scope_constraints_unchanged` as a canary against exactly this.
- **Setting `visibility = community`.** This ticket defines the enum and the two D17 rules;
  only the P3 review outcome may assign the widest value.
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
- `test_visibility_defaults_to_the_narrowest_value` — a new intake is `task_scoped`, never
  `private` and never `community`, whatever the request body asks for.
- `test_community_visibility_is_not_settable_by_a_user` — a contributor (and an admin acting
  outside the review path) cannot set `community`; it is a review outcome, mirroring 007's
  rule that promotion to `benchmark`/`listed` is never a user toggle.
- `test_scope_stays_two_valued` — inserting `scope = 'private'` fails, and
  `task_scoped_intake_has_task` and the `(repo_url, source_commit, scope)` unique key are
  unchanged from their P0 definitions. The mirror of 203's canary, asserted from this side.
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
- `McpIntake`: `services/api/src/ge_api/db/tables/catalog.py:255`, constraints at `:273-285`.
  Read the docstring before designing anything — it already argues why `task_scoped` is
  terminal and legal, why each review step is its own column, and (in the `scope` column
  comment at `:299`) that `scope` is the two-stage §5.4 vocabulary. That comment is the
  argument for why visibility is a separate column. It also notes `ge_core` has no model for
  this record, which is a small gap this ticket closes on the write side.
- Enum home: `packages/ge-core/src/ge_core/models/catalog.py`, which already holds
  `McpTransport:35`, `SecurityReviewState:43`, `ComponentKind:131`, and `ImageDigestSource:147`.
  `ComponentVisibility` goes beside them and P2's 203 imports it — one definition, two tables.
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
how a private-across-my-tasks server is stored, and it has no concept of component visibility
at all.** D17 defines visibility for tasks and §8.4h asserts components use "the same
visibility model", without §7.1 giving components a column for it. `McpIntake.scope` has
exactly two values and `task_scoped` is constrained to carry a `task_id`, so a server private
to an author but shared across their tasks has no representable state today.

Resolved across waves rather than in one ticket: a shared `ComponentVisibility` enum
(`task_scoped | private | community`) defined here and imported by P2's 203, as a `visibility`
column on both `mcp_intake` and `registry_components`, with `scope` left alone. §7.1 should
gain the column, and §8.4h's "same visibility model" should say which values it means —
D17's task states (`private | shared | collaborative | rfq_submitted | benchmark | listed`)
do not map onto components, so "the same model" is true of the *rules* (narrowest default,
widening is a review outcome) and not of the *values*.

The alternative reading remains worth settling explicitly: that §8.4h intends review before
*any* cross-task reuse, which would delete the `private` value and be a materially stricter
product.
