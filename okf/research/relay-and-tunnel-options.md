---
type: research
title: "Research: Relay and Tunnel Options for Self-Hosted Model Servers"
description: "Comparison of frp, bore, sish, chisel, cloudflared, ngrok, and Tailscale tsnet as the mechanism that lets a user's model server reach the platform without exposing it, and why frp was chosen."
resource: "infra/relay/frp-release.toml"
tags:
  - research
  - relay
  - tunnel
  - frp
  - self-hosted
  - networking
timestamp: "2026-09-02T14:00:00Z"
status: stable
sources:
  - "infra/relay/frp-release.toml"
  - "infra/relay/frps.toml"
  - "packages/ge-core/src/ge_core/relay/plugin_protocol.py"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-09-20T00:00:00Z"
  method: "docs review by the ticket-144 research lane; frp 0.71.0 downloaded, digest-checked, and run locally on 2026-09-02; re-read against infra/relay/frp-release.toml on 2026-09-20 after CLAUDE.md's rewrite to one-sentence-per-rule format renumbered the rule the toml file cites in its comment (now 'CLAUDE.md Dependencies rule 1'); the 0.71.0 pin and the 14-day quarantine are unchanged"
  status: pass
stale_after: "2027-09-02"
related:
  - "okf/research/local-model-server-facts.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/runbooks/relay-operations.md"
depends_on: []
implements: []
supersedes: []
---

# Research: Relay and Tunnel Options for Self-Hosted Model Servers

## The requirement

A user runs LM Studio, Ollama, vLLM, or a LiteLLM proxy on their own
machine. The platform's LiteLLM gateway must reach it, from a Docker worker
or a GCP Batch VM, without the user exposing a port to the internet and
without the user having the codebase (the platform is not open source). Many
users at once, so the ingress each one gets has to be assigned by us and
tied to that user alone.

LM Studio's own LM Link does not meet this: it is a private Tailscale mesh
between a user's enrolled devices and leaves consumers pointed at
`localhost:1234`. It cannot reach our workers.

## Candidates

| Option | Shape | Per-user auth | Port assignment by us | TLS | Client the user runs | Verdict |
|--------|-------|---------------|-----------------------|-----|----------------------|---------|
| **frp** (fatedier/frp, Go) | reverse proxy: `frpc` dials `frps`, server exposes a TCP port | HTTP server plugin decides `Login`/`NewProxy` per user token | yes — plugin sees `remote_port` and rejects any but the assigned one; `allowPorts` bounds the range | built in (`transport.tls.force`) | one static binary + a rendered `frpc.toml` | **chosen** |
| bore (Rust) | minimal TCP tunnel | one shared secret for all clients | client asks for a port; no server-side policy hook | none | one binary | fallback only; no per-user auth, no TLS |
| sish | SSH-based reverse tunnels | SSH keys per user | server maps ports; policy via config, no request hook | SSH | the user's `ssh` client | workable but pushes SSH key management onto users |
| chisel (Go) | TCP over HTTP/WebSocket | users file with allowed remotes | allowed-remote patterns per user | via reverse proxy | one binary | plausible; policy is a static file, not a live decision |
| cloudflared | Cloudflare Tunnel | Cloudflare account per tunnel | Cloudflare owns ingress | yes | cloudflared | third-party account per user; policy outside our control |
| ngrok | commercial tunnel | ngrok account per user | ngrok owns ingress | yes | ngrok agent | commercial dependency per user; not a platform we can allocate from |
| Tailscale tsnet | mesh VPN | tailnet membership | none (mesh, not ports) | WireGuard | tailscale | needs users on our tailnet; not multi-tenant in the sense required |

Feature claims for bore, sish, chisel, cloudflared, and ngrok are from their
documentation as read on 2026-09-02 and were not exercised; frp's were
exercised (download, digest check, `frps --version`, local run).

## What Cloudflare Tunnel is, and where GCP fits

Cloudflare Tunnel is Cloudflare's outbound-only connector: a `cloudflared`
process on the user's machine dials Cloudflare's edge, and Cloudflare
publishes the service under a hostname it terminates. No inbound port is
opened. Two shapes exist: *quick tunnels* (`cloudflared tunnel --url
http://localhost:1234`) need no account and hand out a random
`trycloudflare.com` URL with no access control; *named tunnels* need a
Cloudflare account and a domain on Cloudflare, are created with a
per-tunnel token, and can sit behind Cloudflare Access policies. Pricing
as understood on 2026-09-02, not re-verified against the current price
list: Cloudflare Tunnel itself is on the free plan, and Cloudflare Access
(Zero Trust) is free up to a small seat count. What it costs the platform
is the dependency: every user's ingress belongs to a Cloudflare account,
either the user's or ours, and port allocation, revocation, and policy
live in Cloudflare's control plane rather than in `relay_slots`.

GCP has no equivalent product for reaching *into* a user's home network;
Identity-Aware Proxy TCP forwarding and Private Service Connect reach GCP
resources, not a laptop. What GCP does provide is the relay host itself:
`frps` on one small Compute Engine VM with a static address, TLS from a
managed certificate or Let's Encrypt, port `7000` open on the firewall and
the allocated range bound to loopback. That keeps the whole path inside
infrastructure the platform already runs, with no per-user third-party
account.

## Why frp

- **The plugin is exactly the hook for "we assign the port."** `frps` calls
  our API for `Login`, `NewProxy`, `CloseProxy`, and `Ping`, sending `user`,
  `metas`, `proxy_name`, `proxy_type`, and `remote_port`. The API rejects a
  login whose token does not match a live endpoint and a proxy whose port is
  not that endpoint's slot. No shared secret exists.
- **One binary, six platforms, one pinned release.** `infra/relay/frp-release.toml`
  pins 0.71.0 (released 2026-08-14, past the 14-day quarantine) with a
  sha256 per asset; the app renders the download list from that manifest.
- **Assigned ports are private.** `proxyBindAddr = "127.0.0.1"` keeps every
  assigned port off the public interface; only the platform LiteLLM and API
  reach them.
- **TLS is native**, so the user's connector traffic is encrypted without a
  fronting proxy.

Known frp caveat: `frps` sends no authentication header to plugins, so the
operator secret travels as the last path segment of the plugin route and the
API compares it in constant time.

## If frp proves heavy

bore is the fallback: smaller, but it would need a fronting TLS terminator
and a port-policy layer we would write ourselves, which is most of what frp
already provides.
