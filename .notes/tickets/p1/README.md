# P1 tickets — the authoring loop

One wave. Scope: everything a contributor needs to **author a good task and know it is
good**, before any marketplace exists. P0 proved one task runs end to end through our own
stack; P1 makes authoring real. Everything is carved from `../../../../studio/.notes/NEXT-GEN/SPEC.md`;
every ticket cites the sections it implements, and where the spec does not cover something
the ticket says so under `## Spec gap` rather than designing it quietly.

Numbered in dependency order; `depends_on` may reference P0 tickets (001–019).

## P1 exit criterion

P1 is not complete when the backend primitives and corresponding screens merely exist. It exits
when one contributor can use the browser to edit a real Harbor bundle, select credentials and
apps, launch the run through the real API and durable worker, watch live progress, read
server-authoritative verifier results, and mint the corrected bundle as a new content digest.
Fixtures and statically extracted trajectories remain valuable conformance inputs, but they do not
satisfy this criterion. The entire path must run through the same API seams a deployed contributor
will use.

**Scope change, 113–115:** MCP and app selection moved into this wave from P3. The reasoning
is that you cannot author a task unless you have your tools, which makes tool selection a
precondition of authoring rather than a marketplace feature. See the boundary below for what
did *not* move.

## Tickets

| id | title | depends on | est |
|----|-------|-----------|-----|
| [101](101-credential-vault.md) | Credential vault — a contributor stores their own provider credentials | — | L |
| [102](102-credential-derived-agent-roster.md) | Derive the agent and model roster from the credentials a user actually holds | 101 | M |
| [103](103-credential-source-eligibility.md) | Give `credential_source` a home — BYO trials are ineligible for delivery | 013, 101 | M |
| [104](104-launch-a-run-from-the-platform.md) | Launch a run from the platform — API to worker to Harbor, metered and attributed | 014, 102 | M |
| [105](105-live-trajectory-stream.md) | Stream a running trial's trajectory to the browser | 104 | L |
| [106](106-verifier-phase-and-criterion-results.md) | The verifier as a second phase — per-criterion results and judge reasoning | 105 | M |
| [107](107-validity-gate-as-an-authoring-instrument.md) | The validity gate as an authoring instrument, not a submission verdict | 010, 104 | L |
| [108](108-bundle-native-authoring.md) | Bundle-native authoring — edit a task in the workbench, mint a draft digest | 007, 010 | L |
| [109](109-fork-to-learn.md) | Fork-to-learn — fork a proven task and read the parent-vs-fork diff | 008, 108 | M |
| [110](110-diagnostics-store.md) | The diagnostics store — versioned, joined by digest, built to be sold | 010 | M |
| [111](111-graded-hinting-ladder.md) | Graded hinting — oracle plus L0–L3, n≥3 per rung, curve classified and stored | 104, 110 | L |
| [112](112-failure-mode-analysis.md) | Failure-mode analysis — is the task at fault, or the agent? | 013, 110 | L |
| [113](113-app-selection.md) | App selection — pick the tools a task's environment mounts | 018, 108 | L |
| [114](114-bring-your-own-mcp.md) | Bring your own MCP server — private to your own tasks, no review | 113 | M |
| [115](115-seed-the-app-catalog.md) | Seed the app catalog — a launch set worth selecting from | 012, 113 | L |

The current parallel frontier is **102** and **103** (101 is DONE), **108** (007 and 010 are
DONE), and **110** (010 is DONE). Keep these as separate lanes: runnable-roster and eligibility,
bundle authoring, and diagnostics storage do not need to serialize behind one another.

Fifteen tickets is over the eight-to-fourteen target this wave was scoped to. The overage is
the three added by the scope change, and 115 is the one that could arguably fold into 113 —
it is kept separate because seeding the catalog is a research and licensing programme with a
different shape and a much softer estimate than a UI surface, and burying it inside 113 would
hide exactly the risk worth seeing.

## The P1 / P3 boundary on contributed MCP servers

Legible in one line: **private use is P1, community promotion is P3.**

| Tier | What it is | Review | Wave |
|---|---|---|---|
| Catalog app | A curated app we packaged and maintain | already reviewed by us | P1 (113 selects, 115 seeds) |
| Task-scoped | A contributor's git URL pinned into one task's image | **none** — blast radius is one task they already control (§5.4 stage 1) | P1 (114) |
| Private cross-task | Reusable across that author's own tasks, invisible to others (§8.4h step 4) | none | P1 (114) |
| Community catalog | Available to everyone, discoverable in the selector | **full §5.4 stage 2 security review**: dependency/CVE scan, secrets scan, license check, declared-vs-actual egress, filesystem scope, human read of the tool surface; rebuilt by us from the pinned commit into a signed image | **P3** |
| Component registry economy | Paid/free flags, publishing flow, contributor credit | — | **P3** |

The schema already draws this line and P1 must not cross it: `McpIntake.scope` is
`task_scoped | catalog`, its docstring says `task_scoped` is "a terminal, legal state — not
an unreviewed backlog item", and the `approved_intake_has_signed_image` constraint makes it
impossible to approve an intake without an image we rebuilt ourselves. 114's acceptance
includes a test asserting the P1 path never sets a review state beyond `task_scoped`, so a
later ticket cannot widen it by accident.

`mcp_intake` therefore has writers in three waves, split by scope rather than by table: **114
owns `task_scoped`**, **P2's 203 owns the promotion submission into `catalog`** (as one of the
four component kinds its publish flow covers), and **P3 owns the review-decision columns and
the signed rebuild**. The shared invariants are `task_scoped_intake_has_task`,
`approved_intake_has_signed_image`, and the `(repo_url, source_commit, scope)` unique key; all
three already exist and neither wave changes this table's constraints without telling the
other. Both sides carry a canary test asserting `scope` is still two-valued.

**Component visibility is a separate column, not a third `scope` value.** 114 defines
`ComponentVisibility = task_scoped | private | community` in `ge_core.models.catalog` and P2's
203 imports it for the identically-named column on `registry_components` — one vocabulary,
two lifecycles (pre- and post-publication). The reason it is not folded into `scope` is that
`scope` is the §5.4 *intake* vocabulary — what was asked for — while visibility is who can see
the result; overloading it would force `task_scoped_intake_has_task` to be loosened for the
private tier (which has no single task) and silently change what the unique key means. Two
rules ride on it, lifted from D17 so components and tasks behave alike: narrowest default, and
`community` only ever as a review outcome — never a user toggle, exactly as 007 treats
`benchmark`/`listed` on tasks. P1 never sets `community`.

## Seams with the P2 wave

Reconciled with `../p2/` directly. Recorded here because each of these is a place two waves
could have built the same thing twice, and one where nobody builds it at all.

| Seam | Owner | Consumers |
|---|---|---|
| Diagnostics store + `diagnostics/<digest>.json` export shape | **110** | P2 207 (delivery package), 210 (suite composition). P2's original 208 duplicated it and is retired. |
| Per-criterion judge results keyed by rewardkit criterion id | **106** | P2 218 (GT capture + calibration) — calibration cannot join `gt_grades` against `trial_rewards`, which is per-dimension only |
| Credential vault, `SecretStore`, shape-based scrubber | **101** | P2 215 (agent-IDE sandbox), which proves the boundary rather than re-implementing it |
| Agent roster derived from credentials | **102** | P2 216 (agent-IDE sessions), filtered to sandbox-capable agents |
| Bundle draft write path | **108** | P2 216 commits authored bundles through it |
| Live ATIF stream | **105** | P2 216 reuses the transport where it fits. A PTY is not an ATIF stream — the viewers stay separate, correctly |
| `credential_source` eligibility rule | **103** (function) | P2 202 declares the target, 204 and 210 re-check |
| `mcp_intake` by scope | **114** (`task_scoped`) | P2 203 (`catalog` submission), P3 (review decision) |

**Unowned, and it should not stay that way: projects + module layout config.** §9 lists it in
P1's scope and neither wave claims it. Layouts are still hardcoded in
`web/src/data/layouts.ts`, whose own docstring says they belong to a server-side `projects`
service — "the ~10% of the dead world object that survives" (§7). It does not block this
wave: the workbench and trial views work against the hardcoded layouts, so authoring is
unaffected. It does block P2's 213/214, which build screens on top of it. Flagged for the
team lead rather than absorbed here, since this wave is already three tickets over its target.

## Definition of done — applies to every ticket

Unchanged from P0. Reproduced so nobody has to open two files:

1. **Acceptance passes** as written in the ticket, with the command output as evidence.
2. **Tests exist and run** under the repo entry point (P0 019). A ticket that adds behaviour
   and no test is not done, whatever its acceptance block says.
3. **A review has been run at `xhigh`** on the ticket's diff, using either `/code-review` or
   `/pr-review-toolkit:review-pr`. Findings are recorded in the ticket file under a
   `## Review` heading, including the ones not fixed.

   **Model policy: Opus only.** Never Haiku, never Sonnet, at any step, including cheap ones
   like summarizing or eligibility checks. `/pr-review-toolkit:review-pr` pins no models and
   inherits the session model, so it satisfies this by default. `/code-review` hardcodes
   Haiku at five steps and Sonnet at one — use it only with those steps overridden to Opus,
   or prefer `review-pr`.
4. **Reasonable findings are fixed** before the ticket closes — same definition of
   "reasonable" as the P0 README, and the same rule that findings which are wrong get a
   one-line rebuttal rather than a silent dismissal.

**Who runs it:** `/code-review` is user-triggered. Agents prepare the diff and stop; they do
not self-certify a review they cannot run.

## Dependency graph

```
                        ┌──▶ 103 (013)
101 ──▶ 102 ──▶ 104 ────┼──▶ 105 ──▶ 106
 │               │      └──▶ 107 (010)
 │               └────────────┐
010 ──▶ 110 ─────────────────┴──▶ 111
 │       └──▶ 112 (013)
 │                                    ┌──▶ 114
 └──▶ 108 (007) ──┬──▶ 113 (018) ─────┤
                  │                   └──▶ 115 (012)
                  └──▶ 109 (008)
```

P0 dependencies in parentheses. 010 (server-side validity gate) and 013 (trial ingest +
`credential_source` column) are the two P0 tickets this wave leans on hardest — and the scope
change adds a third: **018 (composed image builder) is now a hard prerequisite for P1**, where
before it was off P1's path entirely.

## Critical path

Two chains co-dominate, and their landed prerequisites no longer block them:

```
A (run path)        101✓ ──▶ 102 ──▶ 104 ──▶ 105 ──▶ 106

B (tools + authoring)   018✓ ──▶ 113 ──▶ 115
                       108 ──┘
```

**Chain A: 104 is the pivot; 102 is the current blocker.** Live trajectory (105), the authoring
gate (107), and the hint ladder (111) need a real browser-to-API run. Ticket 101's credential
vault and two-role injection path are DONE, so the next risk is allowing 102's roster work to
grow into another provider registry instead of deriving Harbor's declarations.

**Chain B carries the softer estimate.** The content-addressed image builder (018) is DONE, so
108 can establish the bundle write path while catalog research proceeds. Ticket 115 remains the
wave's largest product unknown: licensing and seedability may turn "integrate N apps" from one L
into a continuing curation programme. Report that outcome rather than hiding it inside 113.

Two useful properties of the current shape:

- **108 and 110 start independently now.** 108 unblocks forking and tool selection; 110 is the
  single store 111 and 112 must share. Serializing either behind the run-path chain wastes the
  dependency graph.
- **102 and 103 can run beside them.** 102 advances the launch path; 103 closes delivery
  eligibility. Neither needs the bundle editor or diagnostics schema.
- **The P1 exit is an integrated browser path.** Completing each lane separately is necessary
  but insufficient; the final acceptance must exercise their real seams together.

**105 carries the largest technical unknown.** Its estimate assumes one live projector per
agent; that requirement is a discovery this wave made, not something the spec anticipated
(gap 2 below). If more than two agents need projectors before the wave closes, 105 grows.

## What we found while carving these

Four findings changed a ticket's shape rather than just its wording.

**Harbor's hint plumbing is inert.** §8.4e says "the mechanism needs no Harbor change".
`--hint` and `--hints-file` merge a value into `AgentConfig.kwargs`
(`harbor/src/harbor/cli/sweeps.py:104-107`, `:143-158`), those two writes are the only
occurrences of the `"hint"` key in the whole 0.21.0 source tree, and `BaseAgent.__init__`
(`harbor/src/harbor/agents/base.py:68-80`) ends in `**kwargs` and discards what it does not
name. The hint is accepted and thrown away. 111 therefore builds injection itself, and leads
its acceptance block with an end-to-end assertion that the hint reached the agent's
instruction — because a discarded hint still produces a plausible score, so an injection bug
is invisible.

**ATIF cannot be streamed.** §8.4i's design is "tail the running trial's `agent/` output and
push appended ATIF steps as they land". `agent/trajectory.json` is not appended to — each
agent writes it once, whole, converted from its own native session log at the end of the run
(`harbor/src/harbor/agents/installed/claude_code.py:1495-1520`). Verified against a real
trial: `/Users/djb/Projects/datasets/jobs/2026-08-17__15-02-20/world425-jrf-01__PPELNM2/agent/`
holds a complete 39-step `ATIF-v1.7` document *and* a genuinely append-only codex-native
`sessions/**/rollout-*.jsonl` beside it. So "one format, one renderer" holds post-hoc, not
live, and live rendering costs one projector per agent we offer.

**The app catalog is a surface problem, not a modelling one.** P0 already shipped the whole
data model: `catalog_apps` carries transport, command, args, url, image ref, install lines,
statefulness, seed-data digest, and state-dump command — enough to generate *both* the
`[[environment.mcp_servers]]` entry and the Dockerfile install lines — plus child tables for
domains, the reviewed tool surface with destructive tools marked, and declared credentials.
`McpIntake` models §5.4's two-stage flow with one column per review check and a constraint
forbidding promotion of a supplied binary. What is missing is that **nothing writes to any of
it**, `catalog/` is an empty directory, and `tasks.app_slugs` is derived *from* the bundle
rather than written *to* it. So 113–115 are a selector, a write path, and a curation pass —
not a schema.

**The web is a shell over fixtures.** Four modules, a real module contract, two layouts, and
a data layer where every function resolves an in-memory store (`web/src/data/client.ts`). The
workbench's own comment says it: `startRun` "stands in for POST /tasks/{id}/trials"
(`web/src/app/(app)/tasks/[id]/workbench.tsx:55`). The module contract itself
(`web/src/modules/types.ts`) is in good shape and none of these tickets change it — every web
change lands in `src/data`, which is exactly where that file's docstring says it should.

More is already built than a reader of the spec would guess. Calibration tables
(`gt_grades`, `calibration_points`, `calibration_summaries`), the review pipeline with its
single `transition()` choke point, the durable job service with resume, and cost attribution
keyed for idempotency all exist. What is missing is mostly *reach*: the machinery has no HTTP
front door and no UI wired to it.

## Gaps found in the spec

Each is stated in the ticket that hits it, under `## Spec gap`. Collected here in rough order
of how much they cost.

1. **§8.4e's hint plumbing claim is false** (111). `harbor sweeps --hint` sets an agent kwarg
   no agent reads. Hint injection is ours to build, and it is the piece with a silent failure
   mode.
2. **§8.4i's live-streaming mechanism is not implementable against ATIF** (105). ATIF is
   post-hoc per agent. The spec's "we render one format across agents" property survives for
   storage and replay, not for live view. Worth writing back into D21, along with the
   upstream-contribution option (an incremental ATIF writer) that open question 2 gestures at.
3. **D18 is the thinnest decision relative to what it asks for** (112). Two mentions, one
   section. No output schema, no definition of "the same criterion in the same way", no
   threshold for how many models constitute a spread or what agreement fraction flips an
   attribution, no rule for what happens when attribution and the hint curve disagree, and no
   stated relationship to calibration. Those thresholds decide whether a contributor's task
   gets called broken, so they belong in the spec.
4. **App catalog curation is unresolved and P1 now depends on it** (115). §10 open question 5
   is open, §5.3 calls the shortlist "direction, not a bill of materials", and the research
   pass it says is needed *before* P1 has not happened. Two sub-questions stay unanswered even
   after 115: how many apps we maintain first-party versus accept from contributors, and who
   security-reviews a contributed app image.
5. **The credential vault has no data model** (101), and §8.4j's "the platform never handles
   the credential in plaintext outside the container" is not achievable as written — our API
   receives it and our worker composes the child env. The implementable property is *never
   persisted in plaintext and never logged*. Also no OAuth expiry or refresh story.
6. **`credential_source` is a check with no subject, and "at submission" is not sufficient**
   (103). §5.3c says the `byo_*` rule is "checked at submission", but a submission references
   a task version and §7.1 defines no relation from a submission to the trials that validated
   it — that relation is invented in 103. Worse, a task can be submitted `review_only` on a
   BYO credential, legitimately accepted, and promoted to a benchmark later without passing
   the check again, because promotion is a review outcome rather than a submission. The rule
   needs three enforcement points; §5.3c names one. Now owned across waves — 103 at
   submission, P2's 204 at RFQ acceptance, P2's 210 at suite composition — which is why 103
   ships it as a reusable function rather than a branch inside `open_submission`.
7. **No generation rules for a task's environment stanzas** (113). §5.3 says selection writes
   the MCP entries and install lines and §5.3f says the workbench generates `task.toml` from
   the five-verb contract, but nothing defines how two apps' collect steps compose into the
   single archive `collect` must produce, or what happens when two selected apps collide on a
   name or a port.
8. **No aggregation rule for a hint rung's n runs** (110, 111). Mean, median, or pass rate —
   three answers that classify curves differently right at the `flat_floor` /
   `non_monotonic` boundary, which is the boundary between "flag for human review" and
   "blocker". 110 stores the per-run scores and records which method produced the aggregate,
   so the decision stays visible; product owes the choice.
9. **§7 exposes no write API for bundle content** (108). §5.3d requires the workbench to edit
   bundle files directly; the only route is a whole-archive upload. Related: §5.3d's
   "freely-mutable draft" needs somewhere mutable to live, which contradicts §2's
   content-addressed immutable blobs — a draft workspace is assumed and never described.
10. **Components have no visibility concept at all** (114). D17 defines visibility for tasks
    and §8.4h asserts components use "the same visibility model", but §7.1 gives components no
    column for it — so §8.4h's private-across-my-own-tasks tier has no representable state.
    Resolved across waves as a shared `ComponentVisibility` enum on two tables (see the
    boundary section). §7.1 should gain the column, and §8.4h should say which values it
    means: D17's task states do not map onto components, so "the same model" is true of the
    *rules*, not the *values*. The alternative reading — that §8.4h intends review before
    *any* cross-task reuse — deletes the `private` value and is a materially stricter product;
    worth settling rather than inferring.
11. **No cost-estimation method** (104). §5.5 and §8.7 item 4 make pre-flight refusal ours and
    never say how to estimate an agentic run's spend from a bundle. 104 ships a crude estimate
    and labels it.
12. **§3.4's five gate requirements and §8.4b's four outcomes do not line up** (107). A task
    that clears nop and oracle but fails the canary or a quality check has no named outcome in
    either section.
13. **§5.3a's verifier-build-context tax has no mitigation** (106). Changing one criterion
    requires a docker build, the spec names this as a direct tax on the author→test→fix loop,
    and then proposes nothing. A verifier-only re-run against a completed trial's artifacts is
    the obvious answer and its soundness depends on whether `collect` output is retained after
    grading, which no section states.
14. **The app catalog and the marketplace catalog share a name** (113). §5.3's catalog and
    §8.1's catalog are different things the spec never distinguishes in prose, which has
    already produced a `/catalog` route stub claiming the name for the marketplace one.

Carried forward from P0 and still open: the `[ng]` versus `[ge]` profile-table spelling
(P0 gap 6) is forced by 108, which is the first ticket that writes `task.toml` from a UI.
