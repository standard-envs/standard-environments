---
id: 102
title: Derive the agent and model roster from the credentials a user actually holds
spec: "§8.4a, §8.4j, D14, D22"
depends_on: [101]
estimate: M
---

## Context
§8.4a states the rule plainly: "the model selector is **derived from credentials present**,
not a static list — a viewer with only a Codex token sees Codex agents, not a menu of things
that will fail on submit." §8.4j repeats it for the authoring agent dropdown. It is a small
feature with an outsized effect on the onboarding path this wave exists to make real: the
first thing a new contributor does is pick something to run, and a menu that offers options
their credential cannot satisfy turns their first run into a failure they cannot diagnose.

Today the web has no selector at all — `web/src/data/client.ts` resolves fixtures and the
workbench's `startRun` (`web/src/app/(app)/tasks/[id]/workbench.tsx:54`) just re-selects the
last trial. There is no server-side notion of "which agents can this user run".

The derivation is not a lookup table we invent. Harbor's `AgentFactory._AGENT_MAP`
(`src/harbor/agents/factory.py:25`) is the authoritative roster — 40-odd agents — and each
installed agent declares its own credential envs. This ticket reads that, it does not
restate it.

## Scope
In:
- A resolver in `ge_core` that answers, for a principal: which Harbor agent names are
  runnable, under which credential (or platform balance), and at which billing tier
  (`platform | byo_subscription | byo_api_key`, §5.3c's three rows).
- The roster is built from Harbor's own declarations at import time, not from a hand-written
  constant. Where an agent's credential requirement cannot be read programmatically, the
  agent is listed as **unknown rather than available** — an agent we cannot reason about is
  not one we should offer.
- `GET /agents` returning the resolved roster for the caller, each entry carrying agent name,
  the credential that satisfies it, the tier, and — when unavailable — a reason string the UI
  can render verbatim ("no Anthropic credential", "subscription token, Claude Code only").
- Model selection per agent: a model list is derived from the same credential, not offered
  independently. A Codex `auth.json` credential does not unlock `anthropic/*`.
- **The Anthropic constraint is encoded, not documented.** §5.3c: an Anthropic OAuth token
  may be used only with the Claude Code harness. So an `oauth_subscription` Anthropic
  credential resolves to exactly one agent, and any other agent reports unavailable with that
  reason. Getting this wrong is a licensing problem, not a UX one.
- Web: the run controls in the workbench read `GET /agents` and render only what is runnable,
  with the unavailable entries visible-but-disabled carrying their reason. Hiding them
  entirely makes "why can't I run Codex?" unanswerable.
- Free tier: a user with no credentials and no balance still sees the roster, all disabled,
  plus the cached-trial replay affordance §8.4a promises. An empty screen is the wrong answer
  for the most common first visit.

Not in:
- Actually launching the run (104).
- Provider licensing verification (§5.3c owes it; Gemini is unresearched). This ticket
  encodes the two rows DJB has already settled and marks Gemini `unknown`.
- Pricing or cost estimation per model (104 does the pre-flight estimate).

## Acceptance
```
uv run pytest services/api/tests/test_agents_roster.py -q
```
passes, including:
- `test_roster_is_derived_from_harbor` — the resolver's agent names are a subset of
  `AgentFactory._AGENT_MAP` keys, asserted against the imported map rather than a literal, so
  a Harbor upgrade that adds an agent does not silently drift.
- `test_anthropic_oauth_resolves_to_claude_code_only` — an `oauth_subscription` Anthropic
  credential yields `claude-code` available and every other Anthropic-backed agent
  unavailable with the licensing reason.
- `test_codex_token_does_not_unlock_anthropic_models`.
- `test_no_credentials_yields_full_roster_all_unavailable` — count matches, every entry
  carries a reason, nothing 500s.
- `test_unknown_credential_requirement_is_not_offered` — an agent whose envs cannot be read
  is `unknown`, not `available`.

```
curl -s -H 'X-Dev-User: dev-contributor' localhost:8000/agents | jq '[.[] | select(.available)] | length'
```
returns 0 before registering a credential and a non-zero count after
`POST /settings/credentials` for the matching provider.

```
cd web && pnpm test && pnpm type-check
```
passes with a test that the run controls render a disabled entry carrying its reason string,
not an absent one.

## Notes
- Harbor's roster: `/Users/djb/Projects/datasets/harbor/src/harbor/agents/factory.py:25`
  (`_AGENT_MAP`). Per-agent credentials: `src/harbor/agents/installed/claude_code.py`
  (`api_key_envs`, `CLAUDE_FORCE_OAUTH`) and `codex.py` (`OPENAI_API_KEY`, `auth.json`).
- `BaseAgent.__init__` (`src/harbor/agents/base.py:68-80`) accepts `**kwargs` and discards
  what it does not recognise — which is why "the agent will error if we pass the wrong
  thing" is not a safety net here. See 111 for what that swallowing costs elsewhere.
- Existing capability plumbing to reuse rather than parallel:
  `services/api/src/ge_api/deps.py` and `packages/ge-core/src/ge_core/ports/identity.py:41`
  (`Capability`). Runnability is *not* a capability — it is derived state, and putting it in
  the capability enum would make it a grant somebody can award, which it must never be.
- The web data seam is `web/src/data/client.ts:42` onward; every function there is fixture-
  backed today and the file's own docstring says swapping in the generated client is a change
  to that file only. Keep that true.

## Spec gap
§8.4a specifies the *rule* but not the fallback: what a user sees for a provider whose terms
we have not verified (Gemini, per §5.3c). This ticket adds an `unknown` state that renders as
unavailable-with-reason, which the spec does not describe. If product wants those offered
optimistically, that is a decision to record, not to infer.
