---
id: 413
title: Community surface — a Discord, and the eleven words the spec gives it
spec: "§7 (visibility paragraph), §8.3, VISION_RFC §6"
depends_on: []
estimate: S
---

## Context
The spec mentions community exactly once, in a subordinate clause at the end of §7's
visibility paragraph: "Community coordination (a Discord, contributor announcements) sits
outside the platform — worth having, deliberately not something we build."

That is a defensible scoping decision and it is also the entire specification. There is no
other reference: no onboarding path, no contributor communication channel, no announcement
mechanism, no support route for the domain expert whose first task gets rejected. Meanwhile
§8.3's contributor gate routes a prospective contributor's first submission to a dedicated
review queue and flips them to `contributor` on acceptance, and §8.4a's benchmark surface is
described as "the first thing a visitor sees, and the first thing they learn from". Both
assume people arrive from somewhere and can ask questions when they get stuck. Neither says
where.

This ticket is deliberately thin, because the spec's judgement is probably right: run a Discord,
do not build one. What it should not be is *absent*, because "outside the platform" still needs
someone to do it, and a contributor who cannot ask a question is a contributor who leaves.

## Scope
In:
- **Stand up the Discord**, with the structure decided rather than improvised: channels for
  authoring help, verifier/rewardkit questions, RFQ announcements, and platform status. Written
  down in the repo so it survives whoever sets it up.
- **A code of conduct and a moderation owner.** Named person, not "the team".
- **Outbound hooks from the platform, one direction only.** Announcements the platform already
  knows about are worth pushing: a new RFQ opens, a benchmark suite publishes, a leaderboard
  updates. Implement as a webhook sink behind a small interface, so Discord is one
  configuration and not a dependency — if the community moves to Slack or a forum, that is a
  config change, and this is one of the few places in this wave where that is genuinely true.
- **No inbound path.** The platform must not read commands from a chat channel, and no
  authorization decision may originate there. State it in the ticket so nobody helpfully adds
  a bot later.
- **A support route that is not Discord**, for the things that must not be public: a rejected
  submission, a billing dispute, a credential problem. One email address is sufficient; a
  contributor should never have to debug their own payout in a public channel.
- **Link it from the product**: the benchmark page (§8.4a), the workbench, and the review
  outcome email. A community nobody can find is not one.

Not in:
- Building forum, chat, or comment features inside the platform. The spec's call, and it is
  right — the review pipeline already carries structured feedback (§7 `review`), which is where
  task-specific conversation belongs.
- Contributor reputation and the talent filter (§8.3), which are product, not community.
- Any bidirectional bot.

## Acceptance
```
rg -n "discord|DISCORD" services/api/src --glob '*.py'
```
returns only the webhook sink's configuration, never a client library import in a router.

```
uv run pytest services/api/tests/test_announcements.py -q
```
covers: an RFQ opening emits one announcement; a webhook failure is logged and retried and does
not fail the RFQ transaction; the sink is configurable to a null target so tests and local
development emit nothing.

A written `docs/community.md` exists with the channel structure, the code of conduct, the named
moderation owner, and the private support address. Reviewed by a human, which is the only
acceptance test that means anything for this ticket.

## Spec gap
**The spec is nearly silent on community, and this ticket cannot close that from the outside.**
Eleven words in a parenthetical is not a decision about contributor onboarding, support, or
communication — it is a decision not to *build software* for it, which is a different and much
narrower thing. VISION_RFC §6 makes contributor supply the core of the business and §8.3 builds
a talent filter on top of it; a supply-side business with no stated support or onboarding path
has a gap in the vision doc, not just the tech spec.

Recommend raising it explicitly rather than letting this ticket stand in for the answer: who
owns contributor relations, what a new contributor's first hour looks like, and what happens
when they get stuck. That is a product question, and it should be answered by whoever owns the
product rather than inferred from a clause about visibility.
