---
type: runbook
title: "Runbook: Hosted Dev VM for Invited Friends"
description: "Build the two images on beast, apply the VM, bind the owner, and cut the shared control plane over from the laptop."
resource: "infra/control-plane/dev/hosted_vm.tf"
status: draft
timestamp: "2026-09-27T22:00:00Z"
tags: [hosting, workos, operations, gcp]
verified:
  by: "claude/main-vm-1-app"
  at: "2026-09-28T15:10:00Z"
  details: "Cutover step 2 names the dispatcher race instead of lease claims; 'Before you enable it' keeps the VM off until it uses GCP Temporal and hosting TLS."
  method: "Main VM layer 1 (2026-09-28): the control-plane image stages its runner-code wheels and manifest at /opt/ge/runner-code and sets GE_RUNNER__CODE_WHEELS_DIR; re-read against scripts/build_hosted_image.py (_stage_runner_code) and images/control-plane/Dockerfile; test_build_hosted_image_script green. Earlier: Invite friends (2026-09-25): re-read against activities.start_workflows, JobService.allowed_lanes and service._served_environments (Studio claim_environments) after merging PR 503. Earlier: Invite friends (2026-09-25): principal rulings of 2026-09-27 (GCP Temporal for every non-dev process; TLS from hosting); read against compose.yaml, which still runs a local Temporal dev server and Caddy. Earlier: Invite friends (2026-09-25): read against the lane refusals in routers/tasks.py and routers/authoring.py and the pipeline owner check. Earlier: Invite friends (2026-09-25): read against routers/people.py invitation routes and infra/hosted-vm/env.example. Earlier: Written against scripts/build_hosted_image.py, images/*/Dockerfile, infra/hosted-vm/*, infra/control-plane/dev/hosted_vm.tf and mise.toml hosted-vm:deploy; build-script, next-config and Terraform tests green."
  status: pass
sources:
  - resource: "scripts/build_hosted_image.py"
  - resource: "images/control-plane/Dockerfile"
  - resource: "images/web/Dockerfile"
  - resource: "infra/hosted-vm/compose.yaml"
  - resource: "infra/hosted-vm/Caddyfile"
  - resource: "infra/hosted-vm/env.example"
  - resource: "infra/hosted-vm/startup.sh"
  - resource: "infra/control-plane/dev/hosted_vm.tf"
  - resource: "infra/control-plane/dev/tests/hosted_vm.tftest.hcl"
  - resource: "services/api/src/ge_api/routers/people.py"
related:
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/runbooks/workos-identity-lifecycle.md"
  - "okf/architectures/gcp-control-plane.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: Hosted Dev VM for Invited Friends

The hosted stack is one e2-medium VM (ADR-0010). Caddy answers 80 and 443 and
forwards to the web server on loopback; the API, worker, orchestrator, Temporal
and the Cloud SQL Auth Proxy run from one control-plane image under compose.
Nothing here pulls from Docker Hub.

## Before you enable it

Do not set `hosted_vm_enabled` yet. Since PR 503 every non-dev process uses the
GCP Temporal server, but `compose.yaml` still starts a local dev server, and two
servers dispatching from one database race for job rows. TLS will come from
hosting, not Caddy. The main-VM plan decides both, and this runbook changes with it.

## 1. Build the images on beast

From a clean checkout on the commit to deploy:

```
DOCKER_HOST=ssh://beast uv run python scripts/build_hosted_image.py control-plane
DOCKER_HOST=ssh://beast uv run python scripts/build_hosted_image.py web
```

Each prints `pushed <repository>@sha256:...`. Those two references go in
`deploy.env` as `GE_CONTROL_PLANE_IMAGE` and `GE_WEB_IMAGE`. `--no-push` loads
the image into beast's Docker for a smoke run instead.

The control-plane build also stages the runner-code wheels it was built from
into `/opt/ge/runner-code` with a digest `manifest.json`, and the image sets
`GE_RUNNER__CODE_WHEELS_DIR` to it, so a deployed worker ships batch VMs the code
it runs rather than needing a checkout.

## 2. Apply the VM

Set `hosted_vm_enabled = true` and `hosted_vm_hostname` in
`infra/control-plane/dev/dev.auto.tfvars`, then `mise run control-plane:tf:plan`,
review it, and apply through the confirmed `control-plane:tf:apply` task. The plan
adds the VM, its data disk and snapshot schedule, a static IP, two firewall rules,
two empty secrets and the runtime account's grants. `terraform output hosted_vm_ip`
is the address for DNS.

## 3. Principal-only steps

- Point the hostname's A record at `hosted_vm_ip`.
- In the WorkOS dashboard: add `https://<host>/auth/callback` as a redirect URI
  and `https://<host>/auth/signed-out` as the sign-out URI, enable email code,
  Google and GitHub, and turn sign-up off so only invitations register. Production
  social login needs the owner's own Google and GitHub OAuth apps.
- Add versions to `ge-hosted-control-plane-env` and `ge-hosted-web-env` using the
  names in `infra/hosted-vm/env.example`.

## 4. Move the vault and deploy

Copy the laptop's file vault (`<data_dir>/secrets`) to `/mnt/ge-data/secrets` on
the VM, owned by uid 65532 with mode 0700, so existing credential rows and the
gcpbatch worker key resolve. Then:

```
GE_HOSTED_DEPLOY_ENV=/path/to/deploy.env mise run hosted-vm:deploy
```

The task copies the compose file, Caddyfile and `deploy.env` over IAP and reruns
the boot script, which writes both env files from Secret Manager and starts the stack.

## 5. Cut over

1. Bind the owner's WorkOS subject to `dev-admin` with the reviewed owner-mapping
   script ([identity lifecycle](workos-identity-lifecycle.md)); never by email.
2. Let the laptop's docker-lane jobs finish, then stop its worker and
   orchestrator. Two dispatchers on one database start workflows for the same rows.
3. Leave the fingerprint salt unset on the VM; the shared database's stored
   fingerprints use the default.

## 6. Acceptance

- A visitor at `/` lands on Benchmarks, sees the leaderboard and completed runs,
  and every other link goes to the sign-in page.
- The owner invites a friend's email from Settings → People, and it appears under pending invitations.
- An invited friend signs in with a code, Google or GitHub and arrives as a contributor.
- The owner grants Dev in Settings → People. The dev sees every run and the admin
  sections, launches with their own key, and a platform-funded launch is refused.
- People shows the WorkOS deletion sync as current within 15 minutes.
- A gcpbatch trial runs end to end; the docker lane shows the allowlist reason.

## What the hosted VM does not run

The VM has no docker worker, so task and draft gates and draft image builds answer 409 there; run them on the laptop stack. Dataset pipelines start for the owner only, because classification spends the owner's taxonomy key.
