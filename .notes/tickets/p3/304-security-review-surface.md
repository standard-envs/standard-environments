---
id: 304
title: The security review surface — who judges, what they see, and how a rejection lands
spec: "§5.4 stage 2, §8.4h step 3, §6.2 (`can_review`), §7 (review service)"
depends_on: [303]
estimate: M
---

## Context
§5.4 says approved entries are reviewed and names the checks. It does not say who reviews, what
they look at, what they are allowed to decide, or what happens to a contributor whose component
is rejected. Those four questions are the difference between a gate and a rubber stamp, and
they are entirely unwritten.

They also matter more here than for tasks. A rejected task is feedback on somebody's work. A
rejected component is a security judgment about somebody's code, delivered to a contributor we
want to keep — and the population submitting is "anyone with a GitHub URL", which is the least
filtered input the product has. Getting the failure path wrong loses exactly the domain experts
§8.4 calls "the highest-leverage contribution type."

`review_state` transitions and reviewer assignment exist for tasks in the P2 review pipeline.
This is a different state machine on a different table with different reviewers, and merging
them would be a mistake — `SecurityReviewState`
(`packages/ge-core/src/ge_core/models/catalog.py`) is already separate from `ReviewState` for
that reason.

## Scope
In:
- **A security-reviewer capability, distinct from `can_review`.** §6.2 makes reviewing a
  capability earned through the benchmark's talent-filter path — that path selects for task
  design judgment, which is not the same as reading a tool surface for exfiltration capability.
  Add a separate flag on `user_capabilities` (`db/tables/identity.py:61`) and say plainly in
  the ticket that in P3 the holders are us. See the spec gap.
- **Intake lifecycle routes**: submit for promotion, attach the 303 scan, claim, transition
  `submitted → in_review → approved | rejected`, with the decision, the reviewer, and the
  timestamp recorded on the columns that already exist (`reviewer_id`, `decided_at`,
  `review_notes`).
- **The reviewer's screen** — one page that puts the judgment in front of the judge: the scan's
  findings grouped by check, the enumerated tool surface with each tool's description and the
  scanner's `is_destructive` proposal awaiting confirmation, observed filesystem and network
  behaviour, the license verdict, the repo and pinned commit, and who submitted it. The manual
  read of the tool surface is §5.4's only irreducibly human check; the screen is built around
  it, not around the booleans.
- **Blocking findings cannot be waived silently.** A reviewer may approve over a non-blocking
  finding with a recorded reason. A blocking finding (303's bar) requires an admin override
  that is its own recorded event with its own justification — not a checkbox that looks like
  the others.
- **The failure path, specified.** A rejection carries structured reasons tied to findings plus
  free text, is visible to the submitter, and leaves the component **fully usable privately** —
  rejection means "not for everyone else", never "your work is deleted". Resubmission is a new
  commit and therefore a new intake, per §5.4; the UI must make that the obvious next step
  rather than a dead end.
- **Queue and throughput view**, in the shape §6.4 asks of the review queue: triage-optimized,
  oldest-first with blocked items separated, so a submitter is not waiting behind an item
  nobody can decide.

Not in:
- Promotion mechanics — the signed rebuild and the catalog row (305).
- Revocation after promotion (306).
- The task review pipeline (P2). Share reviewer-assignment mechanics if they fit; do not merge
  the enums or the queues.
- Paying reviewers, or reviewer reputation. §8.3 models contributor reputation; security review
  is not on that ladder and should not be bolted onto it here.

## Acceptance
```
uv run pytest services/api/tests/test_security_review.py -q
```
passes, including:
- `test_can_review_does_not_grant_security_review` — a task reviewer cannot decide an intake.
- `test_blocking_finding_requires_admin_override_with_reason`.
- `test_rejection_leaves_component_usable_privately` — the submitter's own tasks still build
  and run against it after rejection.
- `test_rejection_reasons_visible_to_submitter_and_not_to_others`.
- `test_decision_is_recorded_with_reviewer_and_timestamp`.
- `test_resubmission_requires_a_new_commit` — re-deciding the same intake is refused.

In the web app, `/review` shows a security-review queue for a holder of the capability and does
not show it to a task reviewer. Opening an item shows findings by check and the tool surface
with unconfirmed `is_destructive` proposals marked as unconfirmed.

```
psql -U ge -d ge -c "select review_state, count(*) from mcp_intake group by 1"
```
shows `task_scoped` rows sitting at `task_scoped` indefinitely — assert no job or view sweeps
them into `submitted`. A private component is finished, not queued.

## Spec gap
**Who is allowed to security-review is unspecified, and the obvious answer is wrong.** §6.2
derives review capability from the benchmark talent filter, which measures task design. §8.4
wants a growing community catalog, which implies review volume growing with it, which implies
delegating security review eventually. The spec never connects those. Proposal, to be written
into §5.4: security review is an admin-held capability in P3, explicitly separate from
`can_review`, with delegation deferred until there is a defined competency signal for it — and
recorded as a known scaling limit rather than discovered as one.

Second, and sharper: **the spec never says what a rejection means for the contributor.** §5.4
describes approval and re-review and stops. The proposal above — rejection is scoped to
sharing, never to use — follows from §5.4 stage 1 being unreviewed by design, but it is an
inference, and the difference between "not shared" and "not allowed" is the difference between
a contributor who tries again and one who leaves.

## Notes
- `UserCapability` (`services/api/src/ge_api/db/tables/identity.py:61`) is the existing
  capability table; add a flag there rather than a role.
- The intake columns for the decision already exist (`catalog.py:311-322`, `:330`). This ticket
  writes them; it should not need a migration beyond the capability and the override event.
- §6.4's aesthetic direction applies: throughput-optimized triage, keyboard-friendly, few chrome
  elements. A reviewer working a queue is the user this screen is for.
