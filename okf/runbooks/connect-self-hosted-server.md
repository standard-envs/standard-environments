---
type: runbook
title: "Runbook: Connect a Self-Hosted Model Server"
description: "User-facing steps to register LM Studio, Ollama, vLLM, llama.cpp, Unsloth Studio, or a LiteLLM proxy with the platform through the relay connector or a public HTTPS URL, refresh its models, and certify one as a judge."
resource: "web/src/modules/self-hosted-servers/module.tsx"
tags:
  - runbook
  - self-hosted
  - lm-studio
  - ollama
  - relay
  - frpc
timestamp: "2026-10-07T14:29:58Z"
status: stable
sources:
  - "web/src/modules/self-hosted-servers/module.tsx"
  - "web/src/components/studio-load-form.tsx"
  - "services/api/src/ge_api/routers/endpoints.py"
  - "packages/ge-core/src/ge_core/relay/connector_config.py"
verified:
  by: "claude/worktree-local-round-completion-settings"
  at: "2026-10-07T14:29:58Z"
  details: "PR 762 review round 2 (2026-10-07): the load form passage says the owner and the platform admins see the extra arguments. Earlier: Review fix (2026-10-07): the load form's passage now says the owner sees their extra arguments and everyone else a fingerprint. Earlier: Studio load settings (2026-10-07): the load form's four optional settings start from what the model's last load reported, the platform's own loads reuse them, each run records them, and extra arguments are shown with a run's results. Earlier: Self-hosted reasoning (2026-10-06): added the Reasoning select to Set sampling for runs: where it appears, its values, its start value and when it is fixed or absent. Earlier: Sampling save button (2026-10-06): the section says the launcher waits on an unsaved sampling edit and that the Save button is highlighted when there is one. Earlier: Field help (2026-10-05): the load passage gains a paragraph on the ? beside each load and sampling field and the value suggestions on three load fields. Earlier: Self-hosted sampling (2026-10-04): new Set sampling for runs section for the fields on each model row and in the launcher."
  method: "PR 762 review round 2 (2026-10-07): read the sentence against web lib/studio-load-help.ts and runs.viewer_owns. Earlier: Review fix (2026-10-07): read that sentence against web lib/studio-load-help.ts and runs.run_read. Earlier: Studio load settings (2026-10-07): read that passage against web studio-load-form.tsx (reportedText), lib/studio-load-help.ts, services/studio_control.load_options_for and worker studio_admission._auto_load_options. The rest of the runbook was not re-read. Earlier: Self-hosted reasoning (2026-10-06): read that paragraph against model-sampling-form.tsx, its test and routers/endpoints._sampling_fields; the rest of the note was not re-read. Earlier: Sampling save button (2026-10-06): read the Set sampling section against model-sampling-form.tsx and samplingPendingRefusal, and walked the launcher's form in a browser on a seeded server; the rest of the note was not re-read. Earlier: Field help (2026-10-05): read against web components/ui/field-help.tsx, lib/studio-load-help.ts, components/studio-load-form.tsx and components/model-sampling-form.tsx, and checked in a browser on servers started from the worktree. Earlier: Self-hosted sampling (2026-10-04): read against web components/model-sampling-form.tsx, modules/self-hosted-servers/module.tsx ModelRow, components/agent-selector.tsx and routers/endpoints.py set_user_endpoint_model_sampling. Earlier: OKF sweep (2026-10-02): read the load passage against web/src/lib/harness-routing.ts studioLoadRefusal. Earlier: Self-hosted alias quant (2026-09-30): step 5 gains the build-named alias, its rename on a variant change and the reasoning chip listing stated tiers; read against routers/endpoints.py _model_read (reasoning_efforts, default_reasoning_effort), endpoints.py refresh_endpoint and web lib/self-hosted.ts capabilityChips. Earlier: Roster verdict split (2026-09-30): mapped through self-hosted-servers/module.tsx, whose proven-harness note now takes verdicts; it reads routing.selfHostedSmokeProven, a verdict field, so step 5's proven-harness listing reads the same; re-read steps 5-6 against the diff. Earlier: studio-load layer 2: documented the Load/Unload control on the settings card and launcher (web unit/RTL suite green, no new live probe run); then as before: automated-schema-check; token/clear-checkbox mutual exclusivity fix added 2026-09-15 (unit and component tests only, no new live probe run); prior steps last exercised live on 2026-09-10"
  status: pass
stale_after: "2027-09-10"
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

**Unsloth Studio** — paste Studio's remote-access URL (Settings → Remote &
LAN) as the public URL and its API token as the server token. Studio lists
every cached model with its `quant` and `loaded` flag, so quantization fills
without a second tunnel; speech models are not listed. `/v1/status` adds slots,
context and build for the model that is loaded, so load it before you press
**Refresh models** if you want those facts. Alternatively tunnel the loaded
`llama-server` runtime port (keyless, changes on reload); the row then reads
`llama.cpp`.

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
   - `ge-relay-ca.pem`, the relay's certificate authority. Save it in the
     same folder as `frpc.toml`, which names it, and run `frpc` from that
     folder — the path is read relative to the working directory, and the
     connector refuses to start without the file. It refuses to connect to a
     relay that cannot present a certificate from this CA, so a
     machine-in-the-middle cannot read your connector token or your prompts;
   - the run command per platform.
4. Run the connector while your server is up, for example on Linux or
   macOS:

   ```bash
   ./frpc -c frpc.toml
   ```

   The status chip flips from *waiting for connector* to *connected* within
   a few seconds. A connector that exits immediately with a certificate error
   is missing `ge-relay-ca.pem` or was started from another folder. One that
   exits with a login failure has a token that no longer matches: revoke the
   server and add it again.
5. Press **Refresh models**. Its accessible name is "Refresh models for"
   the server's label, and "Probing models for" that label while the probe
   runs. The platform detects the server kind, lists
   its models with capability chips (tools, vision, reasoning, context,
   loaded), and registers each one with the gateway. Server status updates
   in Settings as the relay connects or disconnects. A connected relay may
   show "seen recently". For llama.cpp GGUF
   servers, the model row also records the active format, exact quantization,
   parameter count, file size, and training context. It derives those facts
   from `/v1/models`, `/props`, and `/slots`. When advertised, the row also
   shows tool and reasoning support, parallel slots, speculative decoding,
   and the llama.cpp build. The local model path is never retained.
   A GGUF model whose exact quantization is still unknown remains visible here
   with a warning but is unavailable in run selectors. Refresh after loading
   the intended build. Each accepted run records the selected quantization;
   retries refuse to proceed if the same alias now resolves to another build.
   The run alias names the build, for example
   `sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m`: loading another
   variant renames the alias on the next refresh (after any running job on
   the old one finishes), and loading the first variant again brings its
   alias back. When the server states effort tiers (Unsloth Studio, for the
   loaded model), the reasoning chip lists them.

## Option B: public HTTPS URL

1. **+ Add server** → *Public HTTPS URL*. Enter the `https://` origin (a
   reverse proxy or a tunnel you already run) and the server token if any.
2. Press **Register and probe**. Registration refuses a literal IP address
   that is not globally routable and hostnames that look local
   (`localhost`, `.local`, `.internal`, `.localhost`). A hostname that
   *resolves* to a private, loopback, link-local, or metadata address is
   caught later, at probe time, and again before every fetch; the connection
   is pinned to the address that was checked and redirects are not followed.
   So a name that only turns private after registration fails on the next
   probe, not on the form.
3. A `401` or `403` means the published server requires authentication. If
   the endpoint has no stored server token, add the server again with its
   token or put it behind a reverse proxy or tunnel that authenticates every
   request. Use the platform relay when the model runtime is intentionally
   keyless. The status message says whether a stored token was actually sent.

## Run against a model

- In the run launcher the model picker lists your models under
  **Self-hosted servers** for a harness with either a retained self-hosted
  proof or a platform-gateway proof for the same current Harbor pin, harness
  source hash and protocol. The inherited flag is admission evidence; only
  `self_hosted_smoke_model` records a real self-hosted proof model. A harness
  with neither proof is shown with its reason.
- The run rides the platform gateway; model calls cost `$0` and compute is
  metered as usual.

## Set sampling for runs

Each model row has **Temperature**, **Top-p** and **Top-k** fields, on the
server's model list and inline in the run launcher once you pick that model.
Type the values a run group should use and press **Save settings** on Studio
or **Save sampling** on other servers; a blank
field uses the server's own default. The platform sends the saved values on
every request of a run that does not set its own, and each run records the
values it was submitted with. On Studio, Run saves and applies pending settings
before submitting. Other servers require Save sampling before launch.
The save button is highlighted when there is an edit.

A model whose server reports a thinking switch (Unsloth Studio, style
`enable_thinking`) also has a **Reasoning** select beside those fields, with the
values the server offers: **on** or **off**. It starts at **on**, is saved by the
same button, and each run records the value it was submitted with. The select is
shown but cannot be changed for a model whose template always reasons, and is
absent for a model with no reported switch.

- Top-k is not applied for agents that use the Anthropic protocol, such as
  Claude Code; temperature and top-p are.
- The values cannot change while a run on the model is queued or running. A
  retry of an older run is refused once the model's values differ from the
  ones that run recorded; submit a new run instead.
- Changing the values clears a judge certification, as any change to the
  served model does.
- If a save answers that the gateway did not confirm it, the model is hidden
  from runs and keeps its previous values. Press **Refresh models** to bring it
  back, then save again.

## Use a model as the judge

1. In the server's model list press **Certify as judge**. The platform
   sends the exact request RewardKit's judge sends (strict JSON schema plus
   `reasoning_effort`) through the gateway and records pass or the server's
   reason (for example an empty reply from a thinking model).
2. Certified models appear under the **self-hosted** judge source. A
   self-hosted judge needs no credential and is accepted only on a run that
   itself rides the gateway.

## Load or unload a Studio model (studio-load layer 2)

Unsloth Studio models share one **Save settings** action for sampling and load
settings on the Servers page and launcher. Context length and lanes are required;
the form uses saved preferences, then observed values, and otherwise asks for
input. GGUF variant, KV cache type, speculative decoding, GPU memory mode and
extra llama.cpp arguments are optional. **Unload** remains separate.

The server must report the requested model, context length, lanes and GGUF
variant before a load succeeds. A mismatch shows requested and actual values
and retains the entered settings. **Run** applies pending settings and waits for
verification before submitting. Sampling-only changes do not reload the model.
Saved load settings survive page refreshes and feed automatic reloads; a manual
load waits for running trials on the endpoint to finish. If a variant changes the
model alias, the launcher updates the selected target and judge to the new
alias. A launch that was waiting on those settings asks you to review the new
selection and retry. The launcher checks the current judge certification on
the saved endpoint before sending the run.

Without a saved request, optional fields use the last reported load settings.
Each run records them: KV cache type and extra arguments determine its round.
Owners and platform admins see extra arguments; other viewers see a fingerprint.

Every field of the load form, and each sampling field, has a **?** beside its
label. Hover, focus or click it to read what the field does and what to enter.
KV cache type, speculative decoding and GPU memory mode also suggest their known
values as you type and still accept any other text. The load form's text lives
in `web/src/lib/studio-load-help.ts`, one row per field; the sampling text comes
from the registry rows the API returns.

## Edit

Press **Edit** on a live row to change its label, public URL (public-URL
servers only), or server token without revoking it. Changing the URL or
token drops the catalog until the next successful probe; the platform
re-probes automatically after saving. A label-only edit does not re-probe.

## Revoke

**Revoke** deletes the gateway deployments, releases the relay port, and
deletes the connector token and server token. The server disappears from the
live list as soon as the revoke succeeds. Select **Show revoked** to load
history. The count appears after the history loads and updates when you revoke
another server with history open. If history fails to load, select **Show
revoked** again. A failed live action shows its own error. Stop `frpc`
afterwards because the revoked connector can no longer log in.
