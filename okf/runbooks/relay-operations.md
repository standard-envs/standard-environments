---
type: runbook
title: "Runbook: Relay Operations"
description: "Operator procedures for the platform relay: installing pinned frps with the GE plugin, settings that must agree, LiteLLM store_model_in_db, checking slots and endpoint status, and recovering from a stuck or leaked connector."
resource: "infra/relay/README.md"
tags:
  - runbook
  - relay
  - frps
  - operations
  - litellm
  - self-hosted
timestamp: "2026-09-02T14:00:00Z"
status: stable
sources:
  - "infra/relay/README.md"
  - "infra/relay/frps.toml"
  - "infra/relay/ge-relay.service"
  - "infra/litellm/config.yaml"
  - "services/api/src/ge_api/services/relay_plugin.py"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-09-02T14:00:00Z"
  method: "automated-schema-check; frps 0.71.0 and the plugin route exercised locally on 2026-09-02"
  status: pass
stale_after: "2027-09-02"
related:
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/research/relay-and-tunnel-options.md"
  - "okf/runbooks/connect-self-hosted-server.md"
depends_on:
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
implements:
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
supersedes: []
---

# Runbook: Relay Operations

## Purpose

Keep the platform relay (`frps` + the GE plugin route) and the gateway's
model registry healthy so users' self-hosted servers stay reachable.

## Install `frps` (once per relay host)

Follow `infra/relay/README.md`: download frp `0.71.0` for the host
architecture, verify the sha256 from `infra/relay/frp-release.toml`, install
`frps` under `/opt/ge-relay`, the shipped `frps.toml` under `/etc/ge-relay`,
and the `ge-relay.service` unit. Put the TLS certificate and key at
`/etc/ge-relay/tls/`.

Edit `frps.toml`:

- `path = "/relay/plugin/<GE_RELAY__PLUGIN_TOKEN>"` — frps sends no
  authentication header to plugins, so the operator secret is the last path
  segment. Keep frps and the API on one host over loopback (`addr =
  "http://127.0.0.1:8000"`) or put TLS between them.
- `allowPorts` must equal `GE_RELAY__PORT_RANGE`.
- `proxyBindAddr = "127.0.0.1"` stays: assigned ports are never public.
- **The relay and gateway hosts run platform services only.** Assigned
  ports carry raw TCP with no authentication, and the API and LiteLLM talk
  over `http://127.0.0.1` carrying the master key, so any local process could
  use a user's server or read that traffic. No untrusted workloads on either
  host; put TLS between them if they are ever split (PR 201 review).

## Settings that must agree

```
GE_RELAY__PUBLIC_HOST=relay.example.com   # what users' connectors dial
GE_RELAY__PUBLIC_PORT=7000
GE_RELAY__INTERNAL_HOST=127.0.0.1         # where LiteLLM/API reach assigned ports
GE_RELAY__PORT_RANGE=20000-20999          # == allowPorts
GE_RELAY__PLUGIN_TOKEN=<random>           # last path segment of the plugin route
GE_METER__LITELLM_BASE_URL=http://127.0.0.1:4000
GE_METER__LITELLM_MASTER_KEY=<master key>
```

`GE_RELAY__PUBLIC_HOST` unset disables relay-mode registration (public-URL
endpoints still work). The gateway settings are required for model
registration and judge certification; without them refresh lists models
but registers nothing and the run surface offers none.

## LiteLLM

- `infra/litellm/config.yaml` carries `general_settings.store_model_in_db:
  true`; LiteLLM needs its own Postgres database (`DATABASE_URL`), never the
  application database.
- Pin the proxy's FastAPI. LiteLLM `1.97.0` declares `fastapi>=0.136.3,<1.0`
  but imports `fastapi.dependencies.utils.get_flat_dependant`, which newer
  FastAPI releases removed: `0.141.1` fails at import, `0.136.3` runs
  (observed 2026-09-02). Whatever environment runs the proxy must pin a
  FastAPI that still ships that symbol.
- Each registered model is a deployment named by its alias with
  `model_info.ge_user_id` and `ge_endpoint_id`; `GET /model/info` with the
  master key lists them for an audit.
- `/model/new` adds the deployment to the live router immediately when the
  proxy already has a router (any configured model); a proxy started with an
  empty `model_list` routes new deployments only after its periodic DB sync.
  Keep the platform wildcard route configured.
- **Egress policy on the gateway host (SPEC §11 R34, ruled 2026-09-02).** The
  platform LiteLLM resolves a pasted public hostname itself on every model
  call, after our registration and probe checks. A user who controls that
  name could re-point it at a private address later. The host that runs the
  proxy must therefore deny outbound traffic to `10.0.0.0/8`,
  `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.0/8`, `169.254.0.0/16` (the
  cloud metadata address included), `::1`, `fc00::/7` and `fe80::/10`,
  except the relay's own internal ports. This is a deploy-checklist item,
  not a code path; relay mode is unaffected because its upstream is always
  the relay host. A scheduled re-resolve that revokes a public endpoint
  whose name turns private is a follow-up (ticket 144 debt).

## Check the relay

```bash
systemctl status ge-relay
tail -n 50 /var/log/ge-relay/frps.log          # logins, NewProxy decisions
```

A rejected login logs the plugin's reason. Common ones:

| Reason | Meaning | Action |
|--------|---------|--------|
| unknown user | first 8 hex of the user field match no endpoint | user's `frpc.toml` is for a revoked or foreign endpoint |
| token mismatch | connector token differs from the stored reference | user must revoke and re-add (tokens are shown once) |
| port not assigned | `remote_port` is not the endpoint's slot | tampered or stale `frpc.toml` |
| proxy type | non-TCP proxy requested | tampered `frpc.toml` |

Endpoint rows (`model_endpoints.status`, `last_seen_at`) and slots
(`relay_slots`) are the state of record; `Login` and `Ping` refresh
`last_seen_at`, `CloseProxy` marks `disconnected`.

## Slot exhaustion

`create_endpoint` raises `RelayExhausted` (HTTP 422 to the user) when the
range has no free port. Widen `GE_RELAY__PORT_RANGE` and `allowPorts`
together and restart both frps and the API; `ensure_slots` adds the new
rows on the next allocation.

## Leaked or stuck connector

Revoking the endpoint from the settings page (or `DELETE
/settings/endpoints/<id>`) deletes its gateway deployments, releases the
slot, and deletes its secrets; the next `Login` from the old connector is
rejected. If frps still shows the proxy, restart `ge-relay`; the plugin
refuses the re-login.

## Local development

The whole chain runs on one machine without TLS certificates: frps with
`transport.tls.force = true` and no cert files uses a generated
certificate; point `GE_RELAY__PUBLIC_HOST` at `127.0.0.1` and the plugin
`addr` at the local API port. LM Studio on `127.0.0.1:1234` with `frpc`
against that frps is the reference setup used on 2026-09-02.

## Prove an agent on a self-hosted model (canary)

Run one real Harbor task through the gateway alias and keep the job in the
benchmark's dated jobs folder. The runner's evidence GC removes the smoke
run directory after cleanup, so `--record-dir` is the durable record.

```bash
ge registry smoke-gateway \
  --task /path/to/harbor-datasets/<benchmark>/tasks/<id> \
  --harness goose \
  --model sh-<8hex>-<slug> \
  --judge sh-<8hex>-<slug> \
  --record-dir /path/to/jobs/<benchmark> \
  --record-tag real-goose-lmstudio-qwen-relay
```

`--judge` sets `REWARDKIT_JUDGE=openai/<alias>` so a judged task grades
through the same alias; the verifier reaches it via `OPENAI_BASE_URL`
under the run's key. LiteLLM must listen on an address the task containers
can route to (the host's LAN address, not loopback), and
`GE_METER__LITELLM_BASE_URL` must carry that address for the canary.
The job lands at `<record-dir>/<YYYY-MM-DD>__<tag>/<YYYY-MM-DD__HH-MM-SS>`
without the runner's credential channels and with the gateway key redacted
from every text file (a binary file holding it is dropped and named in the
provenance), with a `PROVENANCE.md` naming the proof trial id and result digest; the
proof itself goes to `<data_dir>/registry/gateway-smokes.json` and the
roster flips `self_hosted_smoke_proven` for that agent.
