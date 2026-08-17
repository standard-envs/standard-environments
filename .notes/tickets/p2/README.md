# P2 tickets — the market

One wave. Scope: **turn authored tasks into a business.** P0 proves one task runs; P1 makes
authoring good; P2 is where money, review of commercial work, entitlements, and the benchmark
exist — plus agent-assisted authoring, pulled forward from P3 (see below). Everything is carved from `../../../../studio/.notes/NEXT-GEN/SPEC.md` and
`VISION_RFC.md`; every ticket cites the sections it implements, and where the spec does not
cover something the ticket says so under `## Spec gap` rather than designing it quietly.

Numbered in rough dependency order. `depends_on` values below 100 are P0 tickets
(`../001`–`../019`); values in the 100s are P1 (`../p1/101`–`114`).

## Tickets

| id | title | depends on | est |
|----|-------|-----------|-----|
| [201](201-rfq-lifecycle.md) | RFQ lifecycle — states, slot claims, and the two-sided read | 007 | M |
| [202](202-task-submit-targets.md) | Give `ng task submit` a server contract — targets and delivery eligibility | 010, 201, 103 | M |
| [203](203-component-publish-contract.md) | Give `ng component publish` an artifact contract — bytes, not just a row | 005 | M |
| [204](204-rfq-acceptance-bar.md) | The RFQ acceptance bar — machine-checked at review, delivered on acceptance | 201, 202, 218 | M |
| [205](205-listings-and-catalog.md) | Listings and the catalog — customer-visible, never public | 007, 202 | M |
| [206](206-entitlements-and-access-grants.md) | Entitlements — access grants as the only answer to "may this lab see it?" | 007, 205 | M |
| [207](207-delivery-package-and-skus.md) | The delivered package — what is actually in the box, and which SKU bought it | 005, 017, 206, 110 | L |
| ~~208~~ | *[retired](208-diagnostics-as-product.md) — duplicated P1 110, the diagnostics store* | — | — |
| [209](209-ledger-postings-and-compensation.md) | Ledger postings and contributor compensation — the mechanism, not the numbers | 204, 206 | M |
| [210](210-benchmark-suite-composition.md) | Benchmark suite composition — a suite is a bundle of task versions, not a query | 205, 110 | L |
| [211](211-benchmark-runs-and-leaderboard.md) | Benchmark runs and the leaderboard — publish results without publishing the pool | 210, 014 | M |
| [212](212-contributor-qualification-and-reviewers.md) | Contributor qualification and reviewer promotion — the talent filter, made real | 204, 218 | S |
| [213](213-lab-console.md) | Lab console — catalog, RFQs, deliveries, on the real API | 201, 205, 206, 207, 019 | L |
| [214](214-contributor-market-surface.md) | Contributor market surface — open RFQs, claims, submissions, earnings | 201, 202, 209, 019 | M |
| [215](215-authoring-sandbox-ringfence.md) | The authoring sandbox — ringfence first, agent second | 012, 101 | L |
| [216](216-agent-authoring-sessions.md) | Agent authoring sessions — roster, terminal, and commit-back as a draft | 215, 217, 019, 102, 105, 108 | L |
| [217](217-ge-authoring-skill-pack.md) | The `ge-authoring` skill pack — baked, pinned, and version-recorded | 012 | M |
| [218](218-gt-grading-and-calibration.md) | GT grade capture and the calibration report — the number a lab is buying | 106 | M |

Four can start as soon as their P0/P1 dependency lands: **201** (needs 007), **203** (needs
005), **217** (needs 012), **218** (needs P1 106). 203 and 217 are otherwise independent of
this wave.

## Scope change — agent-assisted authoring moved from P3 to P2

215–218's first three are the "agent IDE" (D22, §8.4j), pulled into this wave by the
principal. They are a second track that touches the market track nowhere: nothing in 201–214
depends on them, and their own dependencies are all P0 (012, 019) and P1 (101 the vault, 102
the roster, 105 streaming, 108 the draft-write path).

The split is deliberate and matches the instruction that isolation is first-class:

- **215 is the ringfence** — the sandbox port, the local Docker adapter, and the five
  boundaries §8.4j names (filesystem, network, identity, lifetime, resources), each with an
  enforcement mechanism and a red-team test that tries to break it. It lands **before** the
  terminal, because a sandbox retrofitted around a working session is a sandbox nobody can
  prove.
- **216 is the session** — credential-derived agent roster, PTY streaming, commit-back as a
  draft (never a version, per §5.3d), and the meter on screen.
- **217 is the knowledge** — the `ge-authoring` skill plus the vendored, pinned Harbor and
  `archipelago-to-harbor` skills, baked into the image and version-stamped onto the session.

The spec is thin here on purpose — three substantive mentions (D22, §8.4j, and §8.4h's dev
container) — so these three tickets carry the wave's densest `## Spec gap` sections. The one
worth reading first is 215's: the egress allowlist **cannot be enforced or tested on local
Docker** (§5.3a's verified finding), and unlike the verifier, this container is holding a
contributor's live credential.

## Definition of done

Unchanged from P0 — see `../README.md`. Acceptance passes with command output as evidence,
tests exist and run under the repo entry point (019), a review has been run at `xhigh` with
findings recorded under `## Review` including the ones not fixed, and reasonable findings are
fixed. **Model policy: Opus only, at every step.**

## Dependency graph

```
007 ──▶ 201 ──▶ 202 ──┬──▶ 204 ──┬──▶ 209 ──▶ 214
103 ─────────────────▶┘          ├──▶ 212
106 ──▶ 218 ─────────────────────┘        (218 also feeds 212)
                      └──▶ 205 ──┬──▶ 206 ──▶ 207 ──▶ 213
                                 └──▶ 210 ──▶ 211
P1 110 ──────────────────────────────────▶ 207, 210
005, 017 ────────────────────────────────▶ 207
014 ─────────────────────────────────────▶ 211
019 ─────────────────────────────────────▶ 213, 214
005 ──▶ 203

the agent-IDE track, joined to the market track through nothing:

012, 101 ──▶ 215 ──▶ 216
012 ──▶ 217 ────────▶┘
102, 105, 108, 019 ─▶ 216
```

## Critical path

**201 → 202 → 205 → 206 → 207 → 213** (M + M + M + M + L + L).

Two notes on it. **207 is the schedule risk**: it is the only L before a lab can receive
anything, and it depends on 005's storage decision and 017's image provenance from P0 plus
P1 110's diagnostics store. None of those three are ours to schedule, which is the argument
for pulling the packaging work forward rather than treating it as the last step.

**218 is the quiet one.** It is off the critical path by dependency count and on it by
consequence: without GT capture, 204's calibration bar reports `not_measurable` on every RFQ
and 212's reputation has a permanently null column. It needs only P1 106, so it can start
early — and it should.

**210 → 211** is a parallel L+M chain that shares 205 and P1 110 and joins nothing else. The
benchmark can be built alongside the commercial path rather than after it, which matters
because VISION_RFC §6 makes the benchmark the credibility engine, not a follow-on.

212 and 203 are off the path throughout.

The agent-IDE track's own path is **215 → 216** (L + L), with 217 (M) running beside 215 and
joining at 216. It is shorter than the market path and gated on P1 rather than on anything
here — 215 needs the vault (101), 216 needs the roster, streaming, and draft writes (102, 105,
108) — so it is sequenced by P1's completion, not by ours. If capacity forces a choice,
215 is the half that must not be deferred: 216 without it is a container holding a
contributor's credential with no enforced boundary, which is worse than not shipping the
feature.

## What we found while carving these

**Far more of P2 is modelled than built.** The category B schema for this entire wave already
exists and has **zero callers**:

- `listings`, `listing_sample_tasks`, `listing_domain_tags`, `access_grants`, `rfqs`,
  `rfq_submissions`, `rfq_domain_tags`, `rfq_required_criterion_kinds`, `rfq_required_apps`
  — `services/api/src/ge_api/db/tables/market.py`.
- `ledger_entries` (append-only by trigger, double-entry, `transaction_id` grouping) and
  `cost_attribution` — `db/tables/ledger.py`.
- `gt_grades`, `calibration_points`, `calibration_summaries` — `db/tables/grading.py`.
- `registry_components`, `catalog_apps` + tools + credentials, `mcp_intake`,
  `environment_images` — `db/tables/catalog.py`.

`main.py` wires `bundles, catalog, health, review, tasks, trials` and nothing else, so there
is no market, RFQ, ledger, entitlement, package, or benchmark route in existence. **Most of
this wave is service and route work over a schema that is already argued and constrained** —
which is why the estimates are mostly M rather than L. Read the table docstrings before
designing anything; several of them settle questions the tickets then depend on (why grants
are task-granular, why the ledger is double-entry now, why money is integer cents and
`cost_usd` is the one float).

**The registry publishes rows, not artifacts.** `POST /catalog/components`
(`routers/catalog.py:284`) accepts a **client-supplied digest** with no upload. The platform
records a hash of something it does not hold, cannot verify, cannot security-review, and
cannot hand to anyone. §8.4 requires content-hashed, manifest-validated, security-reviewed
components and §5.4 requires that we rebuild from the pinned commit ourselves. That is 203,
and it is a larger hole than the P0 README's gap 5 suggested.

**There is no export path at all.** `ingest_dataset` reads a `dataset.toml`; nothing writes
one. `images.toml` — the file §8.1a says pins image identity by digest so a buyer pulls the
bytes we measured — appears nowhere in the repo. The entire delivery half of the marketplace
is unbuilt, which is 207.

**The web app is fixtures behind a seam.** `web/src/data/client.ts` is explicitly "the shape
of an eventual `openapi-fetch` call" resolving `fixtures.ts`. That was correct for the
workbench prototype and means the lab console (213) includes the first real client swap.
§6.4's design phase gates both frontend tickets: prototype the catalog, RFQ detail, and review
screens first, then read the module contract off them.

**The agent IDE has no code and two real skill sources.** There is no `skills/` directory
anywhere in this repo and no container path except `local_runner.py`, which delegates every
isolation question to Harbor — an authoring session is an interactive process we own, so it
needs its own port (215). The skills the spec names do exist and were verified on disk:
`/Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor/skills/` (five) and
`/Users/djb/Projects/datasets/harbor/skills/` (six). 217 vendors and pins them rather than
fetching at container start.

**Two P0 invariants do a lot of work in this wave and should not be re-litigated.**
`LISTING_PROVENANCE_TRIGGER` (`db/tables/tasks.py:186`) makes it impossible at the database
level to list a `benchmark_reference` task, which is what stops the apex corpus being sold or
leaked to the labs it benchmarks. `LEDGER_APPEND_ONLY_TRIGGER` makes corrections reversing
entries rather than edits. Both are enforced where the rule lives; tickets that touch them
assert the behaviour, never the DDL text.

## The P1 boundary — reconciled against their real numbers

P1 is 101–114. The wave was carved before that list existed and has been repointed; three
things changed, and the first was a duplicate we removed rather than shipped.

**208 is retired.** It duplicated **P1 110** (the diagnostics store) — same tables, same
digest join, same `diagnostics/<digest>.json` export shape. 207 and 210 now depend on 110. The
number is left standing so a later 208 cannot silently mean something else.

**218 was added.** GT grade capture and the calibration report belong to neither wave by
default, and this wave has two consumers that were about to read a number nobody computes:
204's RFQ bar and 212's reputation. It depends on **P1 106**, because calibration joins on
rewardkit's per-criterion ids and `trial_rewards` is per-dimension until 106 lands.

**The `credential_source` check moved out and its second half moved in.** P1 103 owns the
submission-side eligibility check, so 202 no longer implements it — 202 supplies the declared
target that tells 103 whether the rule applies. But §5.3c's rule is about *delivery and
benchmark inclusion*, and a task can reach either without passing through submission again, so
the second enforcement point is ours: 204 re-checks at RFQ acceptance, 210 at suite
composition.

What we consume and do not rebuild:

| P1 | We use it in |
|----|--------------|
| 101 credential vault (`SecretStore`, scrubber, injection) | 215 injects from it; 215 runs its scrubber at every sandbox egress |
| 102 agent/model roster from held credentials | 216 filters it to sandbox-capable agents rather than computing a second roster |
| 103 `credential_source` eligibility at submission | 202 branches on target; 204 and 210 add the promotion-side check |
| 105 live trajectory streaming | 216 reuses its transport where it fits — a PTY is not an ATIF stream, so the viewers stay separate |
| 106 per-criterion judge results | 218 joins GT grades against them |
| 108 bundle-native draft writes | 216 commits through it, never around it |
| 110 diagnostics store | 207 packages it; 210 requires it for benchmark eligibility |

Two boundaries their wave flagged that land outside both: **community promotion of a
contributed MCP server** (security review) stays P3 — P1 114 covers private and task-scoped
use only, and 203 feeds `mcp_intake` without automating the review. And **projects + module
layout config** is claimed by nobody: layouts are still hardcoded in
`web/src/data/layouts.ts`, whose own docstring says they belong to a server-side `projects`
service. Not in my brief, and worth someone owning before 213 and 214 build screens on top of
hardcoded layout data.

## Spec gaps

Numbered for citation. The first three — **and 13, from the agent-IDE track** — are the ones
that need a decision from DJB before the tickets that hit them can close honestly.

1. **Public trajectories contradict the never-public task pool** (211). §8.3 publishes
   "leaderboard + per-task trajectories (public)"; VISION_RFC §6 keeps the task pool out of
   public training data and customer-visible only. A trajectory carries the instruction and
   most of the solution path, so publishing trajectories publishes the tasks. 211 implements
   the conservative reading — public scores, entitled-only trajectories, behind a per-run flag
   — and refuses to settle the policy in a router.
2. **Purchase has no entity, and revocation has no meaning after delivery** (206). §8.1 says
   a purchase "creates task-granular access grants" and §8.8 records obligations; between them
   there is no order, no quote, and no record of the price agreed at the time. Separately,
   delivery is a portable package by design, so revoking a grant removes platform access and
   nothing else — the spec should say whether "revoke" is a contractual statement or a
   technical control, because the UI implies the latter and the architecture only supports the
   former.
3. **Nothing defines what makes a *task* qualify for the benchmark** (210). VISION_RFC §6's
   qualifying gate admits *contributors*; §8.3's composer says a curator picks
   `benchmark_only` tasks. §8.4e supplies the instruments — discrimination, curve shape,
   calibration — and names no bar, while stating that a task with no cross-agent variance
   "carries no ranking information however clean its curve". 210 requires diagnostics to exist
   and surfaces the numbers without thresholding on them.
4. **§4's CLI verbs have no server contract** (202, 203) — the P0 README's gap 5, now split in
   two: target selection for `ng task submit`, and artifact upload for `ng component publish`.
   Both tickets invent the contract; both should be written back into §4.
5. **`credential_source` has a reader and no writer** (202). 013 adds the column, §5.3c says a
   `byo_*` trial is ineligible for delivery "checked at submission", and nothing specifies who
   sets the value or why a claim of `platform` is trustworthy. The check belongs at submit; the
   write belongs in the runner, and that ticket does not exist.
6. **Who funds the evidence an RFQ bar demands** (204). A lab may require a calibration
   threshold and a minimum count of GT-graded trials; both cost platform-metered runs and human
   time *before* anyone is paid. Contributor, lab, or platform — three answers, three schemas.
   The same question governs the n≥3-runs-per-rung hint curves P1 110 stores.
7. **Exclusive licensing has no defined effect** (205). Whether an exclusive sale delists,
   whether the task stays benchmark-eligible, and what happens to outstanding sample grants are
   all unstated. 205 implements the other two license kinds and refuses to sell `exclusive`
   with an explicit 501.
8. **Compensation has two triggers and the spec names one** (209). VISION_RFC §5 says
   "acceptance, not effort, is what gets paid" *and* "everyone makes money only when a lab gets
   data it accepts" — different moments for a catalog task. §8.2 credits RFQ tasks at
   acceptance; §8.1 says nothing for the catalog channel. 209 implements acceptance for RFQ and
   sale for catalog, and the pair should be stated deliberately rather than inferred.
   Related: an RFQ-delivered task can later be listed and sold again, and nothing prevents
   double-crediting the same work.
9. **Diagnostics are required to sell and produced by nothing scheduled** (207, P1 110). §8.4f
   stores them per version, §8.1a sells them, and no section says when the instruments run —
   so a diagnostics SKU is blocked on someone remembering to run a sweep. Who pays for §8.4e's
   n≥3-runs-per-rung floor is the same question as gap 6.
10. **Component manifests are specified for apps only** (203). Reward functions, harnesses, and
    UI modules are named as component kinds with no declared shape. A component's digest
    computation is also undefined and should reuse the bundle digest rather than inventing a
    second scheme.
11. **RFQ lifecycle edges have no owner** (201). §8.2 lists the states and never says who moves
    them or what `in_review` quantifies over. 201 picks a reading and documents it.
12. **Reputation is named, not defined** (212). "Accepted count, calibration quality, benchmark
    inclusion rate" has no window and no threshold, and `contributors.calibration_score` is a
    nullable float with no writer and no documented meaning. Reviewer promotion stays an admin
    judgement with the inputs displayed until that is settled.

The agent-IDE track (215–217), where the spec is thinnest — three substantive mentions total:

13. **The sandbox's network boundary cannot be enforced or tested locally** (215). §5.3a's
    verified finding is that `no-network` is unsupported on local Docker and isolation must be
    validated on GKE. That constraint was recorded for the *verifier*, which holds no secrets;
    the authoring sandbox holds a contributor's live model credential, so the same limitation
    is a different-sized problem. The spec should say outright that agent-assisted authoring
    is not safe to expose on the local stack. Relatedly, the allowlist has no contents —
    "model endpoints plus package registries" is a shape, and every registry added is an
    exfiltration channel.
14. **Commit-back has no channel, and the naive one deletes the identity boundary** (215, 216).
    §8.4j forbids platform credentials inside the container *and* says only the committed
    bundle survives. Together those force a host-side pull from the writable mount; giving the
    session a platform token so it can POST would be the obvious implementation and would
    silently undo the boundary. The spec never states this, so it is written into 215's gap
    section and implemented in 216.
15. **What happens to uncommitted work is unaddressed** (216). The container is destroyed on
    idle timeout or hard ceiling and "only the committed bundle survives", which read literally
    loses an afternoon's work to a coffee break. 216 proposes autocommit-on-expiry; discarding
    is defensible for security and must then be said in the UI. Session resume, PTY transport,
    and base-image drift mid-session are unspecified in the same way.
16. **How skills reach the image, and whether we may redistribute them** (217). §5.2a suggests
    `npx skills add` for humans; §8.4j says the session runs "with the skills loaded" without
    saying how. Baked-and-pinned is proposed, because install-at-start would require a package
    registry in every session's allowlist and would make two sessions a week apart differ
    silently. Separately, vendoring `archipelago-to-harbor` and Harbor's skills into an image
    third parties run is a licensing question nobody has asked — §5.3 demands that pass for
    catalog *apps* and says nothing about skills.

And from the ticket added after P1's boundaries landed:

17. **Nobody is assigned to produce GT grades, and two graders have no combination rule**
    (218). §8.2 lets a lab demand `min_gt_graded_trials` and a calibration threshold; §5.2
    describes the calibration loop and never says who grades, how trials are sampled for it, or
    who pays for the human time — gap 6 seen from the supply side. Separately, `gt_grades`
    deliberately permits multiple graders per criterion and nothing says how their scores
    combine into the number a lab is quoted; 218 keeps every pair rather than collapsing to a
    mean, because the case where the humans disagree more than the judge does is the most
    important thing that number could reveal. Scale alignment between rewardkit's normalized
    likert and a human's score is also assumed rather than specified.
18. **Components have no visibility model at all** (203, filed jointly with P1 114). D17
    defines visibility for *tasks*; §8.4h asserts components use "the same visibility model";
    §7.1 gives components no column for it. "The same model" cannot be literally true, because
    D17's task states (`private | shared | collaborative | rfq_submitted | benchmark | listed`)
    do not map onto a component. What transfers is the **rules** — narrowest by default,
    widening is a review outcome — not the **values**. Both waves adopt a shared
    `ComponentVisibility` (`task_scoped | private | community`, defined by 114) rather than
    overloading `mcp_intake.scope`, whose two-stage vocabulary and two constraints would both
    change meaning under a third value. §7.1 should gain the column; §8.4h should say which
    values it means. The stricter reading stays open and neither wave settles it by shipping:
    §8.4h may intend review before *any* cross-task reuse, which deletes `private` entirely.
