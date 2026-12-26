---
type: adr
title: "ADR-0102: Store non-model service credentials in the existing vault"
description: "External service keys such as Linear live in the existing credential vault under SERVICE_PROVIDERS, excluded from model, machine, default, and job-environment flows."
tags: [adr, credentials, vault, linear, security]
timestamp: "2026-12-26"
status: stable
related:
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1644"
  - "https://linear.app/standard-environments/issue/STA-1620"
  - "https://linear.app/standard-environments/issue/STA-1610"
---

# ADR-0102: Store non-model service credentials in the existing vault

## Context

Workflow refinement needs an owner's Linear personal API key without creating a parallel secret store. Storing that key in `user_credentials` reuses owner-scoped encryption, save, replace, revoke, and exact-value scrubbing. A Linear key cannot call models, start compute machines, act as a provider default, or enter a job environment.

## Decision

Add a `SERVICE_PROVIDERS` registry (`packages/ge-core/src/ge_core/models/service_providers.py`) with `SERVICE_DELIVERY = "service"`, parallel to `COMPUTE_PROVIDERS` and `TASK_SECRETS`. Register `CredentialProvider.LINEAR` (`"linear"`, Alembic revision `e7c4b2a9d108`) with kind `CredentialKind.API_KEY` and identity endpoint `https://api.linear.app/graphql`.

Validate service keys on save and secret replacement with a read-only GraphQL `viewer { id }` probe (`_graphql_viewer_probe` in `live_probe.py`) using the raw `Authorization: <key>` header and `follow_redirects=False`. Reject secrets containing non-ASCII, whitespace, or control characters (`require_header_safe_secret` -> HTTP 422) before any HTTP request leaves. Only HTTP 401 or 403 rejects the key as invalid (HTTP 422); HTTP 200 responses with a non-empty `errors` array, partial errors, missing `data.viewer.id`, invalid JSON, redirects, rate limits, or upstream outages return `ProbeVerdict.UNAVAILABLE` (HTTP 503) without echoing provider response bodies.

Exclude service credentials from every model, plugin, default, and job-environment path:
- `env_for` raises `CredentialNotMaterialisable` for every kind on a service provider, and `reject_kind_without_a_path` refuses any kind outside the provider's row before registration or proxy discovery.
- `assert_usable_for_run`, `select_credentials_for_job`, `candidate_credentials_for_agent`, and `rerun_credential` exclude service credentials (`_is_service_credential`), while preserving existing compute credential behavior.
- `set_default_credential` refuses service credentials (HTTP 409) and `CredentialVault` hides `Make default` for service rows even when deployment option metadata is missing or stale.
- `login_parts` returns `()` and `resolve_start_env` refuses service credentials so no `start.sh` launch passes a service key into a job `.env`.
- `plugin_runs._check_route` refuses service credentials even when `agent is None`, and `picks_through_gateway` returns `False` for them, while preserving existing compute and model behavior for `agent is None`.
- `TeamSeatPicker` filters out service, compute, task, and admin credentials using server options with a descriptor fallback when options are missing or stale.
- `UNSUPPORTED_USAGE` marks `(LINEAR, API_KEY)` unsupported without calling Linear.
- No guessed token prefix regex is added to `sensitive-key-policy.json`; saved keys are masked by exact value via `live_secrets` / `current_secrets`.

## Consequences

Linear personal API keys use the existing vault's encryption, add, replace, revoke, and exact-value scrubbing without entering model, default, plugin-pick, or job-environment flows. Plugin selection and scoped Linear API calls build on this vault row in follow-up work under STA-1620 without altering model-pick storage or defaults.
