---
type: architecture
title: "Network topology"
description: "Which machines sit in which private network, what each accepts and reaches, and why batch VMs take a public address."
resource: "infra/gcpbatch/main.tf"
tags:
  - architecture
  - network
  - infrastructure
  - cost
timestamp: "2026-11-11T18:30:00Z"
status: draft
sources:
  - resource: "infra/gcpbatch/main.tf"
  - resource: "infra/gcpbatch/README.md"
  - resource: "infra/control-plane/dev/network_app.tf"
  - resource: "infra/control-plane/dev/temporal.tf"
  - resource: "infra/control-plane/dev/zero.tf"
  - resource: "infra/control-plane/dev/main_vm.tf"
  - resource: "infra/control-plane/modules/cloud-sql/main.tf"
  - resource: "infra/sandboxes/network.tf"
  - resource: "infra/sandboxes/firewall.tf"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/source-build-network.md"
  - "okf/architectures/platform-gateway.md"
  - "okf/runbooks/main-vm.md"
depends_on: []
implements: []
supersedes: []
---

# Network topology

Every machine dials out and almost nothing accepts a connection. This note is the one
place that says, for each piece, which private network it sits in, what may reach it and
what it reaches. It was read from the live project on 2026-11-11 with `gcloud`; the
Terraform named in `sources` declares the same things. The picture is section 6 of the
[platform architecture diagram](../diagrams/ge-okf-architecture.png) (refreshed 2026-11-26 from the configuration, not a live read), and the short
version is the "What can reach what" table in the [system design page](../diagrams/system-design.html).

## The private networks

| Network | Range | Holds |
| --- | --- | --- |
| `ge-dev-app` | `10.123.0.0/24`, us-east1 | The main VM (`10.123.0.2`) and the Zero VM (`10.123.0.3`). Cloud SQL's private address (`10.124.0.3`) is not in this subnet: it sits on the service-peering range `10.124.0.0/20`, which Google peers to this network. Peering is not transitive, so that address is reachable from `ge-dev-app` only, not from `ge-dev-temporal` |
| `ge-dev-temporal` | `10.122.0.0/28`, us-east1 | The Temporal VM (`10.122.0.2`). Peered with `ge-dev-app` in both directions |
| `ge-batch-vpc` | `10.121.0.0/16`, one `/20` subnet in each of nine US regions | Batch VMs, one or two per trial, for the life of one trial phase; since 2026-11-16 also one VM per queued GitHub review job, which takes the Batch lane's network settings ([review runners](review-runners.md)) |
| `se-sandboxes` | `10.125.0.0/20` for sandbox VMs and `10.125.16.0/24` for their gateway machine, us-east1, in a Google project of its own | No machine yet. [`infra/sandboxes`](../../infra/sandboxes/README.md) declares it (STA-1154, 2026-12-22), and it exists once the release that carries that change has applied it. It is peered with no other network |

Private Google Access is on in every subnet but the sandbox VMs' own. It matters only for a VM with no public
address, which is what a batch VM is when `GE_GCPBATCH__EXTERNAL_IP` is off. Every VM
running today has a public address and reaches GCS, Artifact Registry, Pub/Sub and KMS
by the ordinary route to Google's APIs. Those services decide access by the caller's
service account, never by where the call came from.

Google's stock `default` network also still exists in the app's project, with its stock rules
that allow SSH and RDP from anywhere. No machine is attached to it.

## What each piece accepts and reaches

| Piece | Address | Accepts | Reaches out to |
| --- | --- | --- | --- |
| Main VM `ge-dev-main` | Private, plus the reserved public address `34.74.189.73` for outbound calls | SSH from Google IAP (`35.235.240.0/20`). All web traffic arrives down the Cloudflare tunnel `ge-main`, which the VM opens outward: browsers, and every service that calls the app's public address with a signature or token (for example the WorkOS, Slack and GitHub webhooks, the gateway's saved-key hook and the Zero VM's authorization check) | Cloud SQL by private address, Temporal on 7233, Zero on 4848, Google's APIs, the gateway |
| Temporal VM `ge-dev-temporal` | Private, plus a public address for outbound | Port 7233 three ways: from `10.123.0.0/24`; from Google IAP, which also carries SSH (22) and the admin page (8080) and is what `mise run temporal:tunnel` uses; and from the tailnet, where the VM is `ge-temporal`. The frontend requires a client certificate on every path (`infra/temporal/README.md`). An explicit firewall rule denies every other inbound packet | Cloud SQL |
| Zero VM `ge-dev-zero` | Private, plus a public address for outbound | Port 4848 from machines tagged `ge-dev-main`; SSH from IAP. The tunnel sends only `/sync/*` on to it | Cloud SQL |
| Cloud SQL `ge-dev-pg` | Private `10.124.0.3`; a public address is also on | The app dials the private address with IAM login. The public address has no authorized network, so it answers only connections made through Google's connector with a valid identity; it stays on for developer laptops, and the Temporal VM's Cloud SQL Auth Proxy sits in a network the private range does not reach | Nothing |
| Batch VMs | A temporary public address each, in the hosted deployment | Nothing: `ge-batch-deny-ingress` denies all inbound | Anything: `ge-batch-allow-egress`. In practice the gateway's runtime facade, model providers, package and image hosts, GCS and Artifact Registry |
| Gateway runtime facade `ge-litellm-poc-runtime` | Public Cloud Run URL | Any caller, but only inference routes, and each call needs that job's own key | The gateway service below, to which it forwards those routes. It holds no database access and calls no provider itself |
| Gateway service `ge-litellm-poc` | Public Cloud Run URL | Only four service accounts hold `roles/run.invoker` (Cloud Run IAM): the facade's (`ge-litellm-poc-runtime`), the main VM's runtime account that the API and worker run as (`ge-dev-runtime`), the catalog-sync job's (`ge-litellm-poc-catalog-sync`) and the gateway control account (`ge-litellm-poc-control`) | Model providers, and its key store `ge-litellm-poc-pg`, a separate small Cloud SQL instance with a public address and no authorized network |
| Cloud Run jobs (`ge-plugin-run`, `ge-billing`, the gateway syncs) | None | Nothing: they are started, run and exit | Cloud SQL, GCS, the gateway |

A model call from a batch VM therefore goes VM, facade, gateway service, provider; a failed call is traced in that order.

The control plane never connects to a batch VM. It launches and watches a job through
Google's Batch API, and the VM ships each phase's files to GCS
([lane contract](lane-contract.md)).

## Firewall rules, as deployed

```
# ge-batch-vpc
ge-batch-deny-ingress          IN   0.0.0.0/0        deny all
ge-batch-allow-egress          OUT  0.0.0.0/0        allow all

# ge-dev-app
ge-dev-app-iap-ssh             IN   35.235.240.0/20  tcp:22    -> ge-dev-main
ge-dev-zero-iap-ssh            IN   35.235.240.0/20  tcp:22    -> ge-dev-zero
ge-dev-zero-from-main          IN   tag ge-dev-main  tcp:4848  -> ge-dev-zero

# ge-dev-temporal
ge-dev-temporal-allow-clients  IN   10.123.0.0/24    tcp:7233
ge-dev-temporal-allow-iap      IN   35.235.240.0/20  tcp:22,7233,8080
ge-dev-temporal-deny-ingress   IN   0.0.0.0/0        deny all
```

The rules of `se-sandboxes` are the table in [`infra/sandboxes/firewall.tf`](../../infra/sandboxes/firewall.tf),
which is what Terraform declares and not a live read. Its `sandbox-to-gateway` rule opens
TCP ports `8443` and `8444` (the web proxy) from the sandbox range. One rule denies TCP
port 25 out of every machine on that network, sandboxes and gateway alike.

## The tailnet

The Temporal VM also runs Tailscale and joins the tailnet as `ge-temporal` (auth key in
Secret Manager, `ge-dev-temporal-tailscale-authkey`). Tailscale connects outward, so it
needs no inbound firewall rule and none of the rules above is for it. On the VM,
`infra/temporal/tailnet.nft` drops everything arriving on the tailnet interface except
port 7233: the admin page has no login, so it, SSH and the HTTP API stay on IAP. The API can also open an isolated userspace Tailscale node for an owner's
[linked proxy](platform-gateway.md). It changes no host routes or DNS settings
and uses none of the Temporal VM's credentials.

Google drops any inbound packet that no rule allows, so `ge-dev-app`, which has no deny
rule of its own, is as closed to the internet as the Temporal and batch networks. Outbound is
open on all three; `se-sandboxes` has outbound rules of its own. A public address on a VM
is therefore its way out and not a way in.

## Why batch VMs take a public address

Until 2026-11-10 batch VMs had no public address and left through Cloud NAT, one gateway
per region. NAT bills $0.045 for every GiB in either direction. A Codex trial pulls 0.75
to 1.5 GiB of model responses (measured on 22 VMs, 2026-11-10), on top of images and
packages. Data coming in to a VM that has its own address is not billed, and the address
itself costs under a cent an hour.

`GE_GCPBATCH__EXTERNAL_IP=true` in the hosted deployment gives each VM a temporary public
address, drawn from the region's `IN_USE_ADDRESSES` quota, which placement reads like the
CPU and disk rows. The nine NAT gateways stay declared for the case where the setting is
off. `infra/gcpbatch/README.md` says they bill nothing while no VM uses them; that has
not been checked against the bill (see Not verified). The settings and the NAT port history are in
[`infra/gcpbatch/README.md`](../../infra/gcpbatch/README.md).

Batch VMs are Spot by default in the hosted deployment (`GE_GCPBATCH__PROVISIONING_MODEL=SPOT`;
the code default is `STANDARD`, and a launch may choose either through
`sandbox.provisioning_model`). Google may take a Spot VM back at any time, and a phase
that loses its VM is re-run from scratch, up to twice. A standard VM is not preempted.

## What was measured and parked on 2026-11-11

A pull-through package cache (Artifact Registry remote repositories for PyPI and npm)
was probed and not built. From a VM on `ge-batch-subnet` with its own public address, a
warm cache was not faster than the public servers for the Claude Code and Codex npm
installs or a pip download, and a cold pull was about twice as slow. A private cache
answers 401 to a client with no Google credentials, which a task container never has.
Production job records showed nine package failures in 30 days, all apt during agent
setup between Oct 28 and Nov 1, when VMs still shared NAT addresses. Agent setup is a
median of 4 to 27 seconds across 3,657 trials. The plan and probe record are in the
principal's notes repository under `plans/2026-11-11-package-cache-plan.md`.

## Not verified

- Whether the idle NAT gateways bill nothing in practice. The README says so; the bill
  for 2026-11-11 was not yet available when this was written.
- The Cloudflare side of the tunnel (its routes and access policy) was not read; only
  the VM side was.
- The `default` network's rules were listed but nothing was changed.
- Who is on the tailnet and what its access rules allow was not read; only the VM's side was.
- Which address the Temporal and Zero VMs' database connections use was not read from the
  machines. The private range is unreachable from `ge-dev-temporal`, so Temporal's proxy
  cannot be using it.
