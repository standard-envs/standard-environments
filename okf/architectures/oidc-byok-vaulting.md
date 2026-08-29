---
type: architecture
title: "OIDC and BYOK Credential Vaulting Architecture"
description: "Multi-tenant OIDC authentication, Bring-Your-Own-Key (BYOK) credential vaulting, and runtime token isolation architecture."
resource: "packages/ge-core/src/ge_core/models/credential.py"
tags:
  - architecture
  - security
  - oidc
  - byok
  - credentials
  - token-isolation
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
  - ".notes/planning/138-agy-oauth-transport.md"
  - ".notes/tickets/PROGRESS.md"
  - ".notes/acceptance/p1-118-ticket113/README.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/research/sandbox-providers-and-byok.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes:
  - ".notes/planning/138-agy-oauth-transport.md"
---

# OIDC and BYOK Credential Vaulting Architecture

## Multi-Tenant Security Model

`general-environments` operates on a zero-trust, multi-tenant credential model combining OpenID Connect (OIDC) principal authentication with Bring-Your-Own-Key (BYOK) credential vaulting. The system isolates tenant API keys, OAuth session tokens, and cloud credentials from both persistent database logs and untrusted agent execution environments.

```
 +------------------+        OIDC Bearer JWT
 | Client / User /  | -----------------------------> +-----------------------+
 | CI Pipeline      |                                |  API Gateway (FastAPI)|
 +------------------+                                +-----------+-----------+
                                                                 |
                                       Extract Principal Claims  | (sub, org, roles)
                                                                 v
                                                     +-----------------------+
                                                     | Security Context      |
                                                     | (Tenant Isolation)    |
                                                     +-----------+-----------+
                                                                 |
                                                                 v
                                                     +-----------------------+
                                                     | BYOK Key Vault        |
                                                     | (AES-256-GCM / KMS)   |
                                                     +-----------+-----------+
                                                                 |
               +-------------------------------------------------+-------------------------------------------------+
               |                                                                                                   |
               v                                                                                                   v
+-----------------------------+                                                                     +-----------------------------+
| AGENT RUNTIME (VM 1)        |                                                                     | GRADER RUNTIME (VM 2)       |
| Injects:                    |                                                                     | Injects:                    |
| - OPENROUTER_API_KEY        |                                                                     | - REWARDKIT_JUDGE (Codex)   |
| - Claude/Codex User Token   |                                                                     | - OPENAI_API_KEY            |
| (NO verifier keys injected) |                                                                     | (NO agent keys accessible)  |
+-----------------------------+                                                                     +-----------------------------+
```

## Supported Credential Types

The vault (`packages/ge-core/src/ge_core/models/credential.py` and `ge_core/adapters/local_secrets.py`) supports three primary classes of evaluation credentials:

1. **OAuth Subscription Tokens**:
   - OpenAI Codex `auth.json` session bundles.
   - Claude Code `CLAUDE_CODE_OAUTH_TOKEN` strings.
   - Antigravity OAuth tokens passed via transient environment bridges.
2. **First-Party API Keys**:
   - `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `DEEPSEEK_API_KEY`.
3. **Virtual Gateway Credentials**:
   - `OPENROUTER_API_KEY` scoped to specific upstream models or spending caps.

## AGY OAuth Transport Seam (Ticket 138.D)

When executing LLM judge evaluations or subscription-backed agent runs, the platform transports user OAuth tokens without baking sensitive files into container images:

- **Ephemeral Injection**: The runner mounts tokens into `/tmp/.agy_auth/` as an in-memory `tmpfs` volume or injects them as transient environment variables immediately before binary execution.
- **Short-Lived Lifetime**: Tokens are cleared from memory upon container termination.
- **Automatic Scrubber Ingestion**: Ingest pipelines filter any strings resembling OAuth JWTs, `sk-ant-*`, `sk-proj-*`, or `ghp_*` before saving raw logs to CAS.

## Anti-Exfiltration Invariants

1. **Never Persisted in Database**: Raw API keys and OAuth secrets are never written to PostgreSQL tables or query parameters.
2. **Unidirectional Grader Shield**: Agent execution containers run with an empty verifier secret scope. Even if an agent gains root access within its VM, no verifier credentials exist in the memory space or filesystem.
