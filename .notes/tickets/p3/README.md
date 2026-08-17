# P3 tickets — the community half of extensibility

One wave. Scope: **everything that makes a contributor's work visible to somebody else.**

P1 delivers private use — the app selector, the catalog surface, and adding your own MCP server
by GitHub address for your own tasks, because you cannot author a task without your tools.
P2 delivers the agent IDE — coding agent of choice, sandboxed terminal, and its isolation
design. P3 owns what happens when a contributor wants their component used by people who are
not them: the security review that promotes it, the registry it publishes into, the economics
that credit them for it, and the failure path when a promoted component goes bad.

**The private/community boundary is where P1 ends and P3 begins**, and it is deliberately not a
process or a hand-off document. It is a column: `visibility` on `registry_components` and
`catalog_apps` (301). P1 writes rows at `private` and never touches the other value; P3 owns
every path that reaches `community`. That makes the boundary testable, which a hand-off is not.

Everything is carved from `../../../../studio/.notes/NEXT-GEN/SPEC.md`; every ticket cites the
sections it implements. Numbered in dependency order — nothing depends on a higher number.

## Tickets

| id | title | depends on | est |
|----|-------|-----------|-----|
| [301](301-component-visibility.md) | Component visibility — the column where P1 ends and P3 begins | 007, 101 | S |
| [302](302-scan-sandbox.md) | The scan sandbox — execute unreviewed contributor code in order to observe it | — | M |
| [303](303-component-security-scan.md) | The security scan — the six §5.4 checks, each with evidence behind it | 302 | M |
| [304](304-security-review-surface.md) | The security review surface — who judges, what they see, how a rejection lands | 303 | M |
| [305](305-promotion-and-signed-rebuild.md) | Promotion — signed rebuild from the pinned commit, catalog row, author's publish choice | 301, 304 | M |
| [306](306-revocation-and-rereview.md) | Revocation and re-review — what happens after a shared component goes bad | 305 | M |
| [307](307-component-publish-flow.md) | Component registry publishing flow — one path for all five component kinds | 301, 303 | M |
| [308](308-custom-harness-components.md) | Custom agent harnesses — in the bundle that needs one, or in the registry | 307 | M |
| [309](309-third-party-ui-modules.md) | Third-party UI modules — the same manifest, loaded from outside the tree | 307 | M |
| [310](310-component-economics.md) | Component economics — attribution, credit, and the paid flag | 201, 307 | M |
| [311](311-second-corpus-import.md) | Import a second corpus — prove the conversion path generalizes beyond apex | 006, 017 | L |

Two start with no P3 dependency at all: **302** and **311**. 301 needs only P0's 007 plus
whatever P1 shipped for private components.

**302 → 303 → 304 → 305 → 306 is the wave's centerpiece** — the promotion gate, from the
container that runs unreviewed code, through the evidence, to a human decision, to a signed
rebuild, to the path back out when something turns out to be wrong. Five tickets, because the
spec covers this in one section that names six checks and stops.

### Cross-wave dependency ids

`depends_on` entries below 100 are P0 tickets in `../`. Higher ids refer to earlier waves and
mean the capability, not a specific file that may not be numbered the same way:

| id | stands for |
|----|-----------|
| 101 | P1 — private component use: the app selector, the catalog surface, MCP intake by GitHub URL |
| 201 | P2 — the ledger and settlement |

P2 also owns the agent IDE and its sandbox; nothing in this wave depends on it, and 302 is
scoped so it does not have to.

## Definition of done — applies to every ticket

Unchanged from P0 (`../README.md`): acceptance passes with command output as evidence; tests
exist and run under the repo entry point (019); a review has been run at `xhigh` with findings
recorded under a `## Review` heading including the ones not fixed; reasonable findings are
fixed. **Model policy: Opus only**, at every step including cheap ones. `/code-review`
hardcodes Haiku at five steps and Sonnet at one — use `/pr-review-toolkit:review-pr` or
override those steps.

Two additions specific to this wave:

1. **Anything that executes third-party code executes it in 302's sandbox.** 303's tool
   exercise and 305's rebuild both run contributor code. A ticket that shells out on the API
   host instead is not done, whatever its acceptance block says.
2. **A security boundary is done when a test tries to cross it and fails.** Asserting a boundary
   in prose is not evidence. 302 ships an escape suite; 309 ships the capability-stripping
   test; 305 ships the never-promote-a-supplied-binary test. Those are acceptance, not colour.

## Critical path

```
302 ──▶ 303 ──┬──▶ 304 ──▶ 305 ──▶ 306
              │            ▲
              └──▶ 307 ────┘ (301 also gates 305)
                    ├──▶ 308
                    ├──▶ 309
                    └──▶ 310
301 ──┬───────────────────▶ 305
      └───────────────────▶ 307
311 (independent)
```

Longest chain: **302 → 303 → 304 → 305 → 306** (M + M + M + M + M). It is also the wave's
riskiest chain, because four of its five tickets carry a spec gap that changes the build.

301 is deliberately first and deliberately small: 305 and 307 both filter on it, P1's selector
consumes the same predicate, and three independent answers to "who can see this" is how the
boundary between waves stops being real.

311 shares nothing with the rest and runs throughout, by whoever is not on the review chain.

## What moved, and what that leaves exposed

Six tickets left this wave in the scope reduction: the app selector and the in-platform MCP dev
container went to P1, and the ringfenced session sandbox, credential injection and scrubbing,
the authoring session, and the `ge-authoring` skill went to P2 with the agent IDE. Nothing here
duplicates them.

One consequence is worth stating plainly rather than leaving in a ticket. **P1 now owns cloning
and running arbitrary GitHub repositories, and §5.4 stage 1 requires no review for that path by
design** — "the blast radius is one task the contributor already controls." That reasoning is
sound about *sharing* and says nothing about *execution*: the code still runs on our
infrastructure. The isolation ticket that would have covered it moved to P2 with the agent IDE,
which is later. 302 builds a sandbox for the analysis path and is deliberately scoped so P1 can
adopt it, but somebody has to decide that P1 does — otherwise the least-filtered input in the
product runs in the wave with no containment ticket. Flagged in 302's spec gap as well.

## Gaps found in the spec

Ordered by how much the answer changes the build. Each is also stated in the ticket that hit it,
under a `## Spec gap` heading.

1. **§5.4 requires executing unreviewed code and never says it must be contained** (302).
   Declared-versus-actual egress is only meaningful against a run, so the review pipeline must
   start an unreviewed MCP server and exercise its tools — and the word "sandbox" does not
   appear in the section. §8.4j specifies boundaries for the *authoring* container as a five-row
   table with one enforcement sentence each and no mechanism; nothing at all is written for this
   path. Two unanswered questions: what enforces the boundary (plain containerd with dropped
   capabilities and seccomp is the assumed baseline; whether a gVisor/Kata-class runtime is
   required before public signup is a cluster decision with cost attached), and whether analysis
   shares infrastructure with trials, which §8.7 implies and the trust argument argues against.
2. **"Manifest-validated" is the entire third-party contract and it is one adjective** (307).
   §8.4 never says what a manifest contains for any of the five component kinds. Apps are close
   to `AppDefinition`; reward functions, harnesses, UI modules, and base-image build contexts
   have nothing written down. Changing a manifest format after third parties have published
   against it is the expensive kind of mistake, and it is the one this wave is most likely to
   make.
3. **Who may security-review is unspecified, and the obvious answer is wrong** (304). §6.2
   derives review capability from the benchmark talent filter, which measures task design
   judgment — not the ability to read a tool surface for exfiltration capability. §8.4 wants a
   growing community catalog, which means growing review volume, which eventually means
   delegating. The spec never connects those. 304 proposes an admin-held capability explicitly
   separate from `can_review`, with delegation deferred until there is a competency signal for
   it, recorded as a known scaling limit rather than discovered as one.

Also recorded, smaller but real:

4. **Revocation is entirely unspecified** (306). §5.4 ends at promotion and re-review of new
   releases, and says nothing about a promoted component later found vulnerable — what happens
   to tasks built on it, listings selling those tasks, and suites containing them. 306 proposes
   flag-not-break for tasks and no recall for sold packages (§8.1a makes recall technically
   impossible anyway), and notes that severity probably should gradate the response.
5. **The spec never says what a rejection means for the contributor** (304). It describes
   approval and stops. Rejection scoped to sharing rather than to use follows from §5.4 stage 1
   being unreviewed by design, but it is an inference — and the difference between "not shared"
   and "not allowed" is the difference between a contributor who tries again and one who leaves.
6. **§5.4 sets no severity bar and no scan expiry** (303). Which findings block promotion, and
   whether a 90-day-old scan still counts, are decisions a reviewer would otherwise make
   differently each time.
7. **"Signed image" is stated and nothing signs anything** (305). Real signing with a verifiable
   key and "a reference in a registry we own" give very different guarantees to a buyer who
   pulls images from a delivered package. §5.3e already requires digests over tags for exactly
   this reason, so real signing is the coherent reading — but 018 currently leaves
   `registry_host` NULL, so it is unresolved in code as well as in prose.
8. **§5.1's primary path for a custom harness has no format slot** (308). The harness "ships
   inside the task bundle"; the NG profile (§3.2) has four extensions and none is a harness.
   §8.1a's package contents omit harnesses too, so a buyer can receive a task they cannot run.
9. **§6.3 describes the module contract and not its trust boundary** (309). The four rules are
   enforced by lint and package boundaries — build-time mechanisms that do not bind code we did
   not build. Iframe, compartment, or trust-the-review are all defensible; picking by default is
   not.
10. **Component economics have no defined base** (310). The vision says component authors "earn
    from what's built on their work"; §8.8 prices tasks. Share-of-sale, share-of-platform-take,
    and flat license fee are three different businesses. 310 proposes share-of-sale deducted
    from the platform's take, so using a component never costs the task author income — but this
    is DJB's decision. Same ticket flags that usage-based attribution has an obvious self-dealing
    surface the spec does not acknowledge.
11. **§8.6 describes converting one corpus, never a corpus pipeline** (311). Who owns imported
    tasks, what visibility they land at, and what happens when an upstream corpus is revised
    after ingest are all unanswered — and §5.3d explicitly exempts import from versioning, which
    is fine for a one-shot conversion and silent about the v2 that the apex drift shows is
    normal.
12. **Components get two visibility states where tasks get six** (301). The narrowing is correct
    — a component has no RFQ and no benchmark promotion — but it is undocumented, and an
    undocumented narrowing invites someone to "restore" the missing rungs.
