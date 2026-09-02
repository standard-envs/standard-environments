---
type: runbook
title: "Runbook: Connect a Self-Hosted Model Server"
description: "User-facing steps to register LM Studio, Ollama, vLLM, or a LiteLLM proxy with the platform through the relay connector or a public HTTPS URL, refresh its models, and certify one as a judge."
resource: "web/src/modules/self-hosted-servers/module.tsx"
tags:
  - runbook
  - self-hosted
  - lm-studio
  - ollama
  - relay
  - frpc
timestamp: "2026-09-02T14:00:00Z"
status: stable
sources:
  - "web/src/modules/self-hosted-servers/module.tsx"
  - "services/api/src/ge_api/routers/endpoints.py"
  - "packages/ge-core/src/ge_core/relay/connector_config.py"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-09-02T14:00:00Z"
  method: "automated-schema-check; steps exercised against the local API, frps, frpc, and LM Studio on 2026-09-02"
  status: pass
stale_after: "2027-09-02"
related:
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/research/local-model-server-facts.md"
  - "okf/runbooks/relay-operations.md"
depends_on:
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
implements:
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
supersedes: []
---

# Runbook: Connect a Self-Hosted Model Server

## Purpose

Run platform benchmarks against models served from your own hardware. The
platform never needs a login to your machine and you never open a port: a
small connector dials out to the platform relay, or you point the platform
at a server you already publish over HTTPS.

## Before you start

**LM Studio**

1. Load the model you want to benchmark (or leave JIT loading on so the
   first request loads it).
2. Start the local server (default port `1234`). "Serve on Local Network"
   is not required for the relay — the connector talks to `localhost`.
3. If you want several models available to one run, turn **Auto-Evict**
   off; by default LM Studio keeps only one JIT-loaded model resident.
4. Optional: enable the server auth token. You will paste it into the
   platform as the server token; it is stored write-only.

**Ollama** — the server listens on `11434`. No token is needed. Set
`OLLAMA_NUM_PARALLEL` above 1 if a run will fan out.

**vLLM** — note the `--api-key` you started it with; it becomes the server
token.

**LiteLLM proxy** — a virtual key with access to the models you want becomes
the server token.

## Option A: connect through the relay (recommended)

1. Settings → **Self-hosted servers** → **+ Add server** → *Connect through
   the relay*.
2. Enter a label and the local port your server listens on (presets for
   LM Studio, Ollama, vLLM, LiteLLM), plus the server token if you set one.
3. Press **Get connector config**. The page shows, once:
   - download links for the pinned `frpc` binary per platform, with the
     sha256 to verify;
   - a `frpc.toml` to save next to the binary (it contains your connector
     token — keep it private);
   - the run command per platform.
4. Run the connector while your server is up, for example on Linux or
   macOS:

   ```bash
   ./frpc -c frpc.toml
   ```

   The status chip flips from *waiting for connector* to *connected* within
   a few seconds. If the connector exits with a login failure, the token in
   `frpc.toml` no longer matches (revoke the server and add it again).
5. Press **Refresh models**. The platform detects the server kind, lists
   its models with capability chips (tools, vision, reasoning, context,
   loaded), and registers each one with the gateway.

## Option B: public HTTPS URL

1. **+ Add server** → *Public HTTPS URL*. Enter the `https://` origin (a
   reverse proxy or a tunnel you already run) and the server token if any.
2. Press **Register and probe**. Private, loopback, link-local, and
   metadata addresses are refused, at registration and again before every
   fetch; redirects are not followed.

## Run against a model

- In the run launcher the model picker lists your models under
  **Self-hosted servers** for every harness that holds a retained
  self-hosted proof. A harness without one is shown with its reason.
- The run rides the platform gateway; model calls cost `$0` and compute is
  metered as usual.

## Use a model as the judge

1. In the server's model list press **Certify as judge**. The platform
   sends the exact request RewardKit's judge sends (strict JSON schema plus
   `reasoning_effort`) through the gateway and records pass or the server's
   reason (for example an empty reply from a thinking model).
2. Certified models appear under the **self-hosted** judge source. A
   self-hosted judge needs no credential and is accepted only on a run that
   itself rides the gateway.

## Revoke

**Revoke** deletes the gateway deployments, releases the relay port, and
deletes the connector token and server token. The row stays, greyed, for
receipts. Stop `frpc` afterwards; it will fail to log in from then on.
