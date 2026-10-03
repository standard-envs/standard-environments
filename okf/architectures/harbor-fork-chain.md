---
type: architecture
title: "Harbor Fork Chain: Pin, Wheels, Install and Proof Identity"
description: "How the pinned Harbor fork commit travels from ge-core's pyproject through staged wheels into each image, and how a running process proves which commit it installed."
resource: "packages/ge-core/src/ge_core/harbor/pin.py"
tags:
  - architecture
  - harbor
  - wheels
  - pin
  - smoke-proofs
timestamp: "2026-10-02T16:09:47Z"
status: stable
sources:
  - "packages/ge-core/pyproject.toml"
  - "packages/ge-core/src/ge_core/harbor/pin.py"
  - "scripts/build_batch_runner_image.py"
  - "scripts/build_hosted_image.py"
  - "images/batch-runner/Dockerfile"
  - "images/control-plane/Dockerfile"
verified:
  by: "claude/aws-ec2-lane"
  at: "2026-10-02T16:09:47Z"
  method: "EC2 lane layer 2 (2026-10-02): read against packages/ge-core/pyproject.toml, packages/ge-criteria/pyproject.toml and uv.lock (harbor and harbor-rewardkit entries only); scripts/check_dependency_policy.py ok. Earlier: Attestation only (pyjwt 2.14.0, 2026-10-02): this branch changes only the pyjwt[crypto] pin in packages/ge-core/pyproject.toml (2.13.0 to 2.14.0, token-forgery CVE fixes) and its uv.lock entry; re-read The pin and Changing the pin against the diff: the harbor and harbor-rewardkit pin lines, pin.py, wheel staging and proof identity are unchanged."
  details: "Restacked on main after #615/#616 (2026-10-02): both sides kept; EC2 lane layer 2 (2026-10-02): the pin moved to a050fe15 (harbor-patches PR 18) with only the three pin lines and the lock entries; the control-plane Dockerfile change is openssh-client, not pin staging."
  status: pass
stale_after: "2027-03-30"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/research/wheel-104d81c8-evidence/README.md"
  - "okf/runbooks/beast-wheel-validation.md"
depends_on: []
implements: []
supersedes: []
---

# Harbor Fork Chain: Pin, Wheels, Install and Proof Identity

## The pin

`packages/ge-core/pyproject.toml` pins `harbor` and `harbor-rewardkit` to one
commit of the private fork (`git+…@<40-hex sha>`). `harbor_pin()` in
`ge_core/harbor/pin.py` reads that declaration from ge-core's installed
metadata, refuses a branch or tag, and refuses entries that name two commits.

## Wheels

The images never resolve the private fork. The fork is private, and a build
that resolved it would need a GitHub credential. Instead, `stage_harbor_wheels`
in `scripts/build_batch_runner_image.py` clones the fork on the build host,
checks that `HEAD` is the pinned commit, builds both wheels, and moves them
into the stage directory. It then writes `harbor-wheels.json` beside them with
`write_wheel_manifest`:

```json
{"schema_version": 1, "url": "<fork>", "commit": "<pin>",
 "wheels": [{"filename": "harbor-0.22.0-py3-none-any.whl", "digest": "sha256:<hex>"}, …]}
```

Both image builders call it: `build_batch_runner_image.stage()` for the
toolchain, and `build_hosted_image._stage_control_plane()` for the control
plane. Two separate builds at `104d81c8` produced the same `harbor` wheel: the
digest recorded in
`okf/research/wheel-104d81c8-evidence/wheel-hashes-104d81c8.json` on 2026-09-11
equals the hash prod's install recorded on 2026-09-30.

## Two install paths

- **Git install** (the laptop dev stack, beast checkouts). uv installs from
  the pin, and PEP 610's `direct_url.json` records `vcs_info.commit_id`.
- **Wheel install** (the control-plane and batch-runner images). pip installs
  `/stage/*.whl`, and `direct_url.json` records only `archive_info` with the
  wheel's sha256. Both Dockerfiles copy the manifest out of `/stage` to
  `/opt/ge/harbor-wheels.json` (`pin.WHEEL_MANIFEST_PATH`) before
  `rm -rf /stage`. The batch-runner build also fails unless the manifest names
  the sha256 of the wheel it installed.

## Proof identity

`installed_harbor_commit()` returns `vcs_info.commit_id` for a git install.
For a wheel install, it returns the manifest's commit when a manifest row
carries the sha256 pip recorded. It returns `None` when nothing proves a
commit: no manifest, a hash the manifest does not list, disagreeing hash
fields, or a malformed manifest. The function reports what was installed. Its
callers compare that with the pin:

- `harness_registry._current_source()` goes into every smoke proof's
  `harbor_source` as provenance. Since 2026-09-30 `_apply_gateway_smoke_proofs`
  admits a committed proof by harness and wire protocol only, so a git install,
  a wheel install and an unproven install all admit the same proofs.
- `source_identity._current_harbor_source_pairs()` gates direct-port agents
  (`begin_direct_port_source`). On an unproven install it raises, so direct
  ports inside the batch runner need the manifest.
- `ge doctor` (`_harbor_commit_of` in `cli/src/ge_cli/main.py`) asks the harbor
  binary's own interpreter through `installed_harbor_commit`. It falls back to
  `vcs_info` when that interpreter has no ge-core.

## Changing the pin

To change the pin:

1. Edit the two pin lines in `packages/ge-core/pyproject.toml` and the
   `harbor-rewardkit` line in `packages/ge-criteria/pyproject.toml`, then run
   `uv lock`; `uv lock --check` must pass. (The 2026-10-02 move to `b881e89d`
   changed only those three lines and the five lock entries, and so did the same
   day's move to `a050fe15`, harbor-patches PR 18's EC2 launch options and
   `_before_compose` hook.)
2. Rebuild the control-plane and batch-runner images. Staging records the new
   commit and hashes itself.
3. Nothing else: retained proofs stay admitted, and discovery re-derives each
   harness's facts from the new Harbor, failing only on real provider drift.

No code, Dockerfile or committed manifest changes. A new image that installs
Harbor wheels needs one line that copies the staged manifest to
`/opt/ge/harbor-wheels.json`.

## Runner contract recipe and hosted metadata (2026-10-02)

The batch image now carries the executable Dockerfile recipe hash (`ge.recipe`). The contract formulas retain Harbor, dependency and bootstrap inputs until automatic preparation is enabled, so this foundation does not invalidate existing images. Hosted control-plane builds stage `runner-contract.json` beside the per-job wheels, preserving that expected contract without a git checkout.

Fresh registry probes return an immutable digest for the caller to retain. The shared tag cache records completed lookups and can change when a concurrent probe finishes; it does not bind a later tag lookup to an earlier probe.
