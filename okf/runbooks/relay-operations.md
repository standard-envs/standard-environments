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
timestamp: "2026-10-05T19:58:41Z"
status: stable
sources:
  - "infra/relay/README.md"
  - "infra/relay/frps.toml"
  - "infra/relay/ge-relay.service"
  - "infra/litellm/config.yaml"
  - "services/api/src/ge_api/services/relay_plugin.py"
verified:
  by: "claude/tooling-tmp-guard"
  at: "2026-10-05T19:56:38Z"
  details: "No OS temp folder in tooling (2026-10-05): the install step says the README downloads into /opt/ge-relay and that a test ties its commands to the pinned release. Earlier: Relay plugin port (2026-10-03): the shipped frps.toml plugin addr is 127.0.0.1:8001, the API port; the passage no longer describes a mismatch and names the test that guards it."
  method: "No OS temp folder in tooling (2026-10-05): read against infra/relay/README.md and frp-release.toml; test_the_install_commands_name_the_pinned_release passes. Earlier: Relay plugin port (2026-10-03): read the frps.toml edit passage against infra/relay/frps.toml, the api command in infra/main-vm/compose.yaml, the dev task in mise.toml and packages/ge-core/tests/test_relay_config.py (red on 8000, green on 8001). Earlier: OKF sweep (2026-10-02): read the frps.toml edit passage and the smoke-gateway example against infra/relay/frps.toml, infra/relay/README.md, infra/main-vm/compose.yaml and ge_core/models/self_hosted.py gateway_alias. Review fix (2026-10-03): read it against gateway_alias and _digest in ge_core/models/self_hosted.py. Earlier: automated-schema-check; frps 0.71.0 and the plugin route exercised locally on 2026-09-02"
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

Follow `infra/relay/README.md` (its commands download into `/opt/ge-relay` and remove the
archive; `test_the_install_commands_name_the_pinned_release` keeps them equal to the pin): download frp `0.71.0` for the host
architecture, verify the sha256 from `infra/relay/frp-release.toml`, install
`frps` under `/opt/ge-relay`, the shipped `frps.toml` under `/etc/ge-relay`,
and the `ge-relay.service` unit. The checksum must pass before extraction. Install the
certificate and service-readable private key at the configured TLS paths before starting frps.

Keep `/etc/ge-relay/frps.toml` owned by `root:ge-relay` with mode `0640`. Set the plugin
credential in this installed copy before starting the service. Leave the placeholder in the
checkout.

Edit the installed `frps.toml`:

- `path = "/relay/plugin/<GE_RELAY__PLUGIN_TOKEN>"` — frps sends no
  authentication header to plugins, so the operator secret is the last path
  segment. Keep frps and the API on one host over loopback as shipped. For TLS
  between them, give `addr` an `https://` URL and add `tlsVerify = true` to the
  `[[httpPlugins]]` block, with a certificate the relay host's system CAs trust:
  frps 0.71.0 does not verify an `https://` plugin otherwise. The shipped
  `infra/relay/frps.toml` has `addr =
  "http://127.0.0.1:8001"`, the port the API listens on in
  `infra/main-vm/compose.yaml` and under `mise run dev`;
  `packages/ge-core/tests/test_relay_config.py` fails if the two drift.
- `transport.tls.certFile` and `transport.tls.keyFile` must point at the
  certificate and key for `GE_RELAY__PUBLIC_HOST`. Connectors verify this
  certificate, so a hostname mismatch fails every login.
- `allowPorts` must equal `GE_RELAY__PORT_RANGE`. Check it on every install
  and on every range change: on drift the API allocates a port frps rejects
  at `NewProxy`, and the user's server sits at *waiting for connector*
  forever with nothing wrong on their side.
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
GE_RELAY__TLS_CA_FILE=/etc/ge-relay/tls/ca.pem   # CA frps' certificate chains to
GE_METER__LITELLM_BASE_URL=http://127.0.0.1:4000
GE_METER__LITELLM_MASTER_KEY=<master key>
```

`GE_RELAY__PUBLIC_HOST` unset disables relay-mode registration (public-URL
endpoints still work). `GE_RELAY__TLS_CA_FILE` unset refuses relay
registration outright: the API serves this file to users as
`ge-relay-ca.pem` and the connector pins it, so without it every connector
would accept any certificate on the relay address and leak its token to an
on-path attacker. It is the public CA's root for a real certificate, or the
self-signed certificate itself for local development. The gateway settings are required for model
registration and judge certification; without them refresh lists models
but registers nothing and the run surface offers none.

## LiteLLM

- `infra/litellm/config.yaml` carries `general_settings.store_model_in_db:
  true`; LiteLLM needs its own Postgres database (`DATABASE_URL`), never the
  application database.
- Pin the proxy's FastAPI. LiteLLM `1.97.0` declares `fastapi>=0.136.3,<1.0`
  but imports `fastapi.dependencies.utils.get_flat_dependant`, which newer
  FastAPI releases removed: `0.141.1` fails at import, `0.136.3` runs
  (observed 2026-09-02). A proxy on 1.97.0 must pin a FastAPI that still ships that
  symbol. LiteLLM 1.109.0 imports `proxy_server` under 0.163.2, the version
  `infra/litellm/uv.lock` locks (GHSA-f56c-v883-vx8r) and the production proxy image
  installs over upstream's 0.136.3 (`images/litellm-proxy/`, STA-382).
- Each registered model is a deployment named by its alias with
  `model_info.ge_user_id` and `ge_endpoint_id`; `GET /model/info` with the
  master key lists them for an audit.
- Registration is an upsert: `POST /model/update`, then `/model/new` only if
  the update is refused with a 400 or 404 and `GET /model/info` lists no row
  with that id (a second `/model/new` on one id is a
  500 on 1.97.0). Either call reaches the live router immediately when the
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
| unknown relay user or token | the user field matches no live endpoint, **or** it does and the token differs from the stored reference; the plugin emits one string for both so a probe cannot tell which | `frpc.toml` is for a revoked or foreign endpoint, or its token is stale — the user revokes and re-adds (tokens are shown once) |
| remote port does not match the assigned relay port | `remote_port` is not the endpoint's slot | tampered or stale `frpc.toml` |
| only a tcp proxy is allowed | non-TCP proxy requested | tampered `frpc.toml` |
| proxy name must be 'models' | proxy name is neither `<user>.models` nor bare `models` | tampered `frpc.toml` |

Endpoint rows (`model_endpoints.status`, `last_seen_at`, `relay_lapsed_at`)
and assigned `relay_slots` hold the relay state. `Login` authenticates the
connector. A valid `NewProxy` binds the proxy and sets `last_seen_at`. A `Ping`
from the bound connector renews that timestamp and can restore a relay that the
lapse consumer disconnected after a heartbeat lapse. `CloseProxy` marks the relay
disconnected and clears its lapse timestamp.

## Slot exhaustion

`create_endpoint` catches `RelayExhausted` and re-raises it as
`EndpointRefused`, which the router answers as HTTP 422. Widen
`GE_RELAY__PORT_RANGE` and `allowPorts` together and restart both frps and
the API; `ensure_slots` adds the new rows on the next allocation. A revoked
endpoint's port is not immediately free: it is held for the heartbeat window
(`RELAY_LIVE`, 3 minutes) so a torn-down tunnel cannot be reused by the next
registration, which briefly shrinks the pool after a burst of revocations.

## Leaked or stuck connector

Revoking the endpoint from the settings page (or `DELETE
/settings/endpoints/<id>`) deletes its gateway deployments, releases the
slot, and deletes its secrets; the next `Login` from the old connector is
rejected. If frps still shows the proxy, restart `ge-relay`; the plugin
refuses the re-login.

Revocation does not depend on a healthy gateway. If LiteLLM is unreachable
the endpoint is still revoked, the slot released and the secrets destroyed;
the deployments stay marked undetached (`endpoint_models.gateway_detached_at
IS NULL`) and the delete is retried on the user's next endpoint mutation.
Audit with `GET /model/info` after an outage and expect stragglers. It does
still refuse when no gateway is configured at all, because nothing would
ever run the retry.

## Local development

The whole chain runs on one machine, but not without certificates: the
connector pins the CA, so frps' generated self-signed certificate is not
usable and relay registration is refused while `GE_RELAY__TLS_CA_FILE` is
unset. Generate a certificate for the loopback host and point both frps and
the API at it:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
  -keyout /etc/ge-relay/tls/dev-key.pem \
  -out /etc/ge-relay/tls/dev-cert.pem \
  -subj "/CN=127.0.0.1" -addext "subjectAltName=IP:127.0.0.1"
```

Set `transport.tls.certFile` and `transport.tls.keyFile` in `frps.toml` to
that pair, `GE_RELAY__TLS_CA_FILE=/etc/ge-relay/tls/dev-cert.pem` (a
self-signed certificate is its own CA), `GE_RELAY__PUBLIC_HOST=127.0.0.1`,
and the plugin `addr` at the local API port. LM Studio on `127.0.0.1:1234`
with `frpc` against that frps is the reference setup used on 2026-09-02.

## Prove an agent on a self-hosted model (canary)

Run one real Harbor task through the gateway alias and keep the job in the
benchmark's dated jobs folder. The runner's evidence GC removes the smoke
run directory after cleanup, so `--record-dir` is the durable record.
`smoke-gateway` retains a proof and copies into `--record-dir` only when
`exception_info` is null, verifier `reward == 1.0`, and token usage is positive
(when `--judge` is passed, `agent_result` tokens must be positive because the
shared judge key cannot attribute gateway `key_usage` to the agent alone).

```bash
se registry smoke-gateway \
  --task /path/to/harbor-datasets/<benchmark>/tasks/<id> \
  --harness goose \
  --model sh-<endpoint8hex>-<slug>[-<quant>][-<8hex>] \
  --judge sh-<endpoint8hex>-<slug>[-<quant>][-<8hex>] \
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
