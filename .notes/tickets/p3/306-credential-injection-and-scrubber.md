---
id: 306
title: Credential injection and a shape-aware scrubber for interactive sessions
spec: "D22, D14, §8.4j 'Credential vault', §5.3c"
depends_on: [102, 305]
estimate: M
---

## Context
§8.4j states three non-negotiable rules for credentials in an authoring session, and one of
them is a bug report about somebody else's implementation:

> Credentials are **injected at container start as env vars**, never baked into an image,
> never written to the bundle, never persisted in a trajectory.
>
> **Scrubbed from all captured output.** Harbor's own scrubber is instructive here *and* a
> warning: it string-replaces sensitive values everywhere, so a short value like `"1"`
> corrupts every artifact containing that digit. Our scrubber must key on token *shape*, not
> blind substring replacement, and must refuse to register a credential value under ~8
> characters.

The vault that stores the credentials is P1 (102). This ticket is the boundary crossing: how a
stored credential becomes an environment variable inside a 305 session, and how it is
prevented from coming back out in a trajectory, a log line, a PTY buffer, or a committed
bundle. Those are different code paths and each is a separate way to leak the same secret.

§5.3c is the reason the plumbing is small: Harbor's installed agents each handle their own
auth — `claude_code.py` declares `api_key_envs=("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")`
with a `CLAUDE_FORCE_OAUTH` flag, `codex.py` supports injecting an `auth.json`. So per-agent
credential handling is Harbor's; deciding *which* variables enter *which* container is ours.

## Scope
In:
- **Injection at container start, from the vault, per agent.** The session spec names an
  agent; the injector resolves that agent's credential requirements to a concrete env set
  (including the OAuth-versus-API-key fork §5.3c documents for `claude_code`) and passes them
  at create time. Never a `docker exec` that echoes a secret, never a written file inside the
  image layer, never a build arg.
- **A registry of live secret values scoped to the session**, holding the values the scrubber
  must catch and nothing else, discarded when the session is destroyed.
- **A shape-aware scrubber.** Redaction keys on token shape (provider prefixes, length, entropy,
  known credential-file structures), not on blind substring replacement. It **refuses to
  register** any value shorter than 8 characters and fails the session start rather than
  silently accepting an unscrubbable secret — the spec's "must refuse" is a hard error, not a
  warning.
- **Applied at every capture point, enumerated and tested**: PTY output streamed to the
  browser (308), session logs, the ATIF trajectory if the agent writes one (§8.4i), the audit
  record (305), and the committed bundle. A test per point; a new capture point without a test
  is the way this regresses.
- **Bundle commit rejects credential material.** Before a draft is written back, scan the diff
  for registered values and for credential-shaped strings generally. A hit blocks the commit
  and tells the author which file — "never written to the bundle" is enforced, not requested.
- **`credential_source` is recorded** on anything the session produces, so §5.3c's rule that a
  `byo_*` trial is ineligible for delivery or benchmark inclusion has a value to check. P0's
  README flags this as a spec gap with "no submission path is specified to check it" (gap 3);
  the authoring session is one of the places that populates it.

Not in:
- Vault storage, rotation, and the settings UI (102).
- Per-provider licensing verification. §5.3c owes direct confirmation of each provider's
  subscription terms, Gemini unresearched. That is a legal/product task, not this ticket, but
  the injector must not be built in a way that assumes all providers are permissive.
- Metering and billing of the resulting spend (§5.5).

## Acceptance
```
uv run pytest services/api/tests/test_credential_injection.py -q
```
passes, including:
- `test_short_value_refuses_registration` — a 4-character credential fails session start with
  a clear error, and no container is created.
- `test_scrubber_does_not_corrupt_output` — the regression Harbor's scrubber has: output
  containing ordinary text that merely *contains* a short substring of a secret is unchanged.
- `test_secret_absent_from_pty_stream`, `..._from_session_log`, `..._from_trajectory`,
  `..._from_audit_record` — one test per capture point.
- `test_commit_rejects_bundle_containing_credential` — names the offending file.
- `test_oauth_and_api_key_paths_inject_different_env` for `claude_code`, matching §5.3c.

```
uv run python -m ge_api.cli session create --task <id> --agent claude-code
uv run python -m ge_api.cli session logs <sid> | grep -c '<the injected token>'
```
returns 0, and the same grep against the streamed PTY capture returns 0.

## Spec gap
§8.4j says credentials are "never persisted in a trajectory" but §8.4i makes the trajectory a
live SSE stream to the browser and then an OTel span set retained for cross-run querying. So a
secret has to be caught *before* the stream fan-out, not before storage — redacting at write
time would still have shipped it to the viewer. The spec does not place the scrubber in that
pipeline. Propose: scrub at the tail, between reading the trial/session output and any fan-out,
and state it in §8.4i.

## Notes
- `packages/ge-core/src/ge_core/ports/identity.py` holds the `Principal`; the vault lookup is
  principal-scoped and must never accept a user id from the session itself.
- `packages/ge-core/src/ge_core/adapters/noop_meter.py` is the current metering stub — the
  `credential_source` value belongs on the same records the meter will later read.
- Harbor's agent credential declarations are the source of truth for which env vars matter per
  agent. Read them rather than maintaining a parallel table; a table that drifts from Harbor's
  is a session that fails at launch.
