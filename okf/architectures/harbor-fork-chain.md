---
type: architecture
title: "Harbor Fork Chain: Pin, Wheels, Install and Proof Identity"
description: "How the pinned Harbor fork commit travels from ge-core's pyproject through staged wheels into each image, and how a running process proves which commit it installed."
resource: "packages/ge-cli-core/src/ge_cli_core/harbor/pin.py"
tags:
  - architecture
  - harbor
  - wheels
  - pin
  - smoke-proofs
timestamp: "2026-12-13T01:22:09Z"
status: stable
sources:
  - "packages/ge-core/pyproject.toml"
  - "packages/ge-cli-core/src/ge_cli_core/harbor/pin.py"
  - "scripts/build_batch_runner_image.py"
  - "scripts/build_hosted_image.py"
  - "images/batch-runner/Dockerfile"
  - "images/control-plane/Dockerfile"
  - "images/egress-sidecar/Dockerfile"
verified:
  by: "claude/in-app-plugins"
  at: "2026-10-11T17:38:32Z"
  details: "Attestation only (in-app plugins, 2026-10-11): no text changes; the control-plane image stage adds packages/plugins and leaves the runner images and Harbor pins alone. Earlier: Pin move 056edc7f (2026-10-09): the pin moved from 66d96fd4 to 056edc7f (harbor-patches#27: a failed Claude CLI judge names the reason from its stdout envelope); Changing the pin names that move. Earlier: Pin move 66d96fd4 (2026-10-07): the pin moved from b7a9016d to 66d96fd4 (harbor-patches#26, the agent_settings argument); Changing the pin names that move. Earlier: Pin move b7a9016d (2026-10-06): the pin moved from 2b214569 to b7a9016d (harbor-patches#24 agy MCP config file, #25 antigravity web-tools block); Changing the pin now names that move beside the 2026-10-02 ones. Earlier: Node 24 (2026-10-05): build_hosted_image._stage_web now also archives .nvmrc and the web image's Node installer and checksum row; this note says nothing about the web image's staging or base, so its body is unchanged. Earlier: EC2 lane retired (2026-10-05): attestation only; packages/ge-core/pyproject.toml loses its boto3 line and uv.lock the four AWS SDK packages, and the two Harbor pin lines do not move. Earlier: Control-plane uid (2026-10-03): the image's new useradd layer does not touch how the pinned Harbor wheels are staged or installed."
  method: "Searched for build_hosted_image, the Harbor pin and image targets; unchanged. Not re-read otherwise. Earlier: Pin move 056edc7f (2026-10-09): re-read Changing the pin against the diff: the three pyproject pin lines and the five uv.lock entries, and uv lock moved only harbor and harbor-rewardkit. git diff 66d96fd4..056edc7f in harbor-patches touches only rewardkit's agents.py, its test and two fixtures. The rest of the note was not re-read. Earlier: Pin move 66d96fd4 (2026-10-07): re-read Changing the pin against the diff (the three pyproject pin lines and the five uv.lock entries; uv lock moved only harbor and harbor-rewardkit). git diff b7a9016d..66d96fd4 in harbor-patches touches seven installed-agent adapters, agents/installed/base.py, the openhands-sdk runner and one new test file; the rest of the body was not re-read. Earlier: Pin move b7a9016d (2026-10-06): re-read The pin, Wheels and Changing the pin against the diff (the three pyproject pin lines and the five uv.lock entries; uv lock --check passes). git diff 2b214569..b7a9016d in harbor-patches touches only the antigravity agent, agents/base.py and their tests, so the sidecar context is unchanged and step 3 needs no new COPY. Earlier: Read the note's build_hosted_image passages; they cover the control-plane image, harbor wheels or backups, not _stage_web. Earlier: EC2 lane retired (2026-10-05): attestation only; searched the body for boto, AWS, pyproject and uv lock: every hit is about the harbor and harbor-rewardkit pin lines, which git diff origin/main shows unchanged. Earlier: Scoped publisher check (2026-10-03): read the managed-publication paragraph against scripts/build_batch_runner_image.py.stage_harbor_wheels, runner_code.py backend options and images/batch-runner/Dockerfile hash-locked binary install; recipe/backend tests passed in the 450-test focused run. Earlier: Read the control-plane image section against images/control-plane/Dockerfile: harbor-wheels.json staging and install are unchanged; only a groupadd/useradd layer was added before them. Earlier: Pin move 2b214569 (2026-10-02): re-read The pin, Wheels and Changing the pin against the diff (pyproject pin lines, uv.lock): stage_harbor_wheels built both wheels from 2b214569 with a manifest, uv lock --check passes, the harbor wheel still carries bin/dns-snoop, and the new GPU support (harbor.environments.docker, #23) touches no pin.py, wheel-staging or proof-identity claim."
  status: pass
stale_after: "2027-03-30"
related:
  - "okf/runbooks/harbor-update.md"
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
`ge_cli_core/harbor/pin.py` reads that declaration from ge-core's installed
metadata, refuses a branch or tag, and refuses entries that name two commits.
The published module now omits internal references; pin and proof behavior is unchanged.

## Wheels

The images never resolve the private fork. The fork is private, and a build
that resolved it would need a GitHub credential. Instead, `stage_harbor_wheels`
in `scripts/build_batch_runner_image.py` clones the fork on the build host,
checks that `HEAD` is the pinned commit, builds both wheels with
`build_harbor_wheels`, and moves them into the stage directory. It then writes `harbor-wheels.json` beside them with
`write_wheel_manifest`:

```json
{"schema_version": 1, "url": "<fork>", "commit": "<pin>",
 "wheels": [{"filename": "harbor-0.24.0-py3-none-any.whl", "digest": "sha256:<hex>"}, …]}
```

Both image builders call it: `build_batch_runner_image.stage()` for the
toolchain, and `build_hosted_image._stage_runtime()` for the shared runtime
image beneath the control plane and plugin-run images. Two separate builds at `104d81c8` produced the same `harbor` wheel: the
digest recorded in
`okf/research/wheel-104d81c8-evidence/wheel-hashes-104d81c8.json` on 2026-09-11
equals the hash prod's install recorded on 2026-09-30.

## Two install paths

Managed runner publication supplies `GE_RUNNER_BUILD_BACKENDS` from the immutable
build toolchain. Both private-fork wheel builds then run with `--offline`,
`--no-index` and that verified backend wheelhouse. The batch Dockerfile installs
the locked runtime requirements with `--require-hashes --only-binary=:all:`;
unhashed requirements, substituted wheel bytes and source archives refuse.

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
- `se doctor` (`_harbor_commit_of` in `cli/src/ge_cli/main.py`) asks the harbor
  binary's own interpreter through `installed_harbor_commit`. It falls back to
  `vcs_info` when that interpreter has no ge-core.

## Changing the pin

A new upstream Harbor release reaches the fork through
[Harbor update](../runbooks/harbor-update.md), whose `mise run harbor:pin` does
step 1 below.

To change the pin:

1. Edit the two pin lines in `packages/ge-core/pyproject.toml` and the
   `harbor-rewardkit` line in `packages/ge-criteria/pyproject.toml`, then run
   `uv lock`; `uv lock --check` must pass. (The 2026-10-02 moves to `b881e89d`
   and to `2b214569`, harbor-patches#20/#21 egress sidecar for services with
   explicit networks plus #23 Docker GPU support, changed those three lines and
   the five lock entries; so did the 2026-10-06 move to `b7a9016d`,
   harbor-patches#24 (the antigravity agent writes a task's MCP servers to
   `~/.gemini/config/mcp_config.json` for agy 1.2.x) and #25 (that agent denies web
   search, URL reading and browser tools by default, and an agent given
   `deny_web_*` that cannot enforce it raises), and the 2026-10-07 move to
   `66d96fd4`, harbor-patches#26 (seven installed-agent adapters take one
   `agent_settings` mapping and merge it into the settings file their agent reads),
   and the 2026-10-09 move to `056edc7f`, harbor-patches#27 (a failed Claude CLI judge
   names the reason in its stdout envelope's `result`, such as "Prompt is too long",
   instead of the envelope's first 200 characters), and the 2026-10-13 move to
   `bbc54537`, the first `patched/v0.24.0` stack (upstream Harbor 0.24.0 and RewardKit
   0.2.1; see "Harbor 0.24 pin" in harbor-harness-matrix.md), and the 2026-10-14 move to
   `59a06495`, harbor-patches#31 (antigravity-cli runs every step of a multi-step task), and the
   2026-10-15 move to `c507634d`, harbor-patches#32 (a shared-mode verifier regrades in a
   container rebuilt from the trial's container state records), and the
   2026-10-17 move to `42931676`: harbor-patches#34 rewritten as patch `agy-native-effort-check`
   (antigravity-cli passes the chosen effort to `agy --effort` without guessing support from
   the model name, so `gemini-4-argon` at `medium` runs) and #35, patch `litellm-price-resolution`
   (every agent and the viewer price a model LiteLLM lists only under a provider prefix), and the
   2026-10-18 move to `739a29aa`, harbor-patches#36, patch `prompt-cache-writes` (per-call cache
   writes in step metrics; a Claude RewardKit judge marks its rubric), and the 2026-10-18 move to
   `04f3745a`, harbor-patches#37, patch `shared-step-regrade` (a regrade keeps a shared verifier's
   recorded verdict when its container was not recorded, instead of refusing the trial), and the
   2026-10-18 move to `870fd1c1`, harbor-patches#38, patch `codex-gateway-provider` (a configured
   base URL reaches Codex as a named `[model_providers.harbor_gateway]` provider, so Codex compacts
   locally instead of sending the OpenAI-only compaction item a gateway rejects), and the
   2026-10-19 move to `112aa97d`, harbor-patches#39, patch `grok-session-auth` (grok-build runs on a
   `grok login` session named by `GROK_AUTH_JSON_PATH`, staged in a fresh root-owned directory and
   removed after every step), and the 2026-10-19 move to `c56dab51`, harbor-patches#40, patch
   `compose-cp-absolute-host-paths` (`docker compose cp` gets absolute host paths, so a relative
   trial directory no longer fails every copy and falls back to engine cp or tar), and the
   2026-10-19 move to `64ad4ce5`, harbor-patches#41, patch `grok-session-per-step` (grok-build runs
   each step of a multi-step task under its own `--session-id`; reusing one failed every step after
   the first with "Session ID … is already in use"), and the 2026-10-23 move to `490fd982`,
   harbor-patches#43 and #44, patch `opencode-chat-api` (opencode reaches a custom OpenAI base URL
   over Chat Completions by default, so the gateway's Responses bridge is never used), and the
   same day's move to `c1212726`, harbor-patches#45, patch `opencode-finished-stream-exit` (an
   opencode run whose event stream finished with `stop` and no error event survives the exit 1
   opencode 1.18.35-1.19.4 raises on an unhandled snapshot EPIPE outside a git repo), and the
   2026-10-25 move to `3a3160a2`, harbor-patches#46, patch `agy-cli-adapter` (the agy adapter
   sends `AGY_CLI_DISABLE_AUTO_UPDATE=true`, the only value agy honours), and the 2026-10-27 move to
   `a180a920`, harbor-patches#47, patch `grok-post-run-session` (a GrokBuild agent built after grok
   exits converts the one `chat_history.jsonl` its logs hold, so a plugin run's grok session gets a
   trajectory), and the 2026-10-28 move to `58c547ab`, harbor-patches#48 and #49, patches
   `mini-swe-agent-responses-mcp` and `swe-agent-litellm-mcp` (both agents install `litellm[mcp]`:
   LiteLLM 1.106 imports `mcp` on every model call but declares it only under that extra, so
   neither agent reached a model before), and the same day's move to `d74ee938`,
   harbor-patches#50, patch `aider-accepts-settings` (aider runs with
   `--no-check-model-accepts-settings`, so a reasoning effort the launch admitted reaches the
   model; aider had dropped it with a warning for every gateway alias, which its metadata lacks),
   and the same day's move to `8b4b2d46`, harbor-patches#51 and #52, patches
   `artifact-nested-claim` (a file a declared directory copy already carries is recorded ok,
   not skipped as a host-path collision, a skip that had refused 56 model.patch regrades),
   `artifact-absent-replay` (a declared file the agent never wrote is recorded absent and
   regraded as missing), `reached-verification` (one rule for which agent errors still
   verify) and `artifact-round-trip-gate` (a property test that the regrade accepts
   whatever the collector records).)
2. Rebuild the control-plane image. A remote launch prepares the Batch toolchain
   when needed; staging records the new commit and wheel hashes.
3. If the new Harbor adds or removes a file in its egress sidecar context
   (`harbor-docker-egress-control-sidecar/`), add or drop its `COPY` in
   `images/egress-sidecar/Dockerfile`; the pinned fork carries `bin/dns-snoop` (added by #21 at `2b214569`) and `bin/egress-proxy` (added by #122 at `34f9697d`), and #141 (`3c617951`) removed `gost.yaml`, while the image still installs `/bin/gost` for `source_network.py`;
   `test_gcp_batch_egress` asserts the context and the Dockerfile COPY lines list the same files.
   The Dockerfile pins the direct Debian packages (`ca-certificates`, `curl`, `nftables`) behind
   ARGs so a release rebuild cannot silently float them. The builder serializes each commit
   tag with a per-host lock before inspecting or publishing it.
4. Retained proofs stay admitted, and discovery re-derives each harness's facts from
   the new Harbor, failing only on real provider drift. When it fails, update that row's
   `evidence` or `gateway_evidence` in `provider_support.py` to the new source and say
   what moved (opencode's `--model` line at `19860751`, 2026-10-23).

No other code, Dockerfile or committed manifest changes. A new image that installs
Harbor wheels needs one line that copies the staged manifest to
`/opt/ge/harbor-wheels.json`.


## Runner preparation (2026-10-01)

The batch toolchain contract now includes the executable runner recipe hash (`ge.recipe`). Hosted control-plane builds stage `runner-contract.json` beside the per-job wheels, preserving the expected Harbor/dependency/bootstrap/recipe contract without a git checkout. A launch prepares missing Batch toolchains through Temporal instead of requiring a manual Batch image rebuild.

Fresh registry probes return an immutable digest for the caller to retain. The resolver keeps no tag cache (2026-11-21), so a later lookup of the same tag reads the registry again and can return a different digest.

## Skill2Env integration (removed 2026-11-21)

Skill2Env was removed on 2026-11-21 (#2571), including its `skill2env` batch image target, its `ge_core.plugins.skill2env.runtime` entrypoint and its local backend. It never changed the Harbor pin, wheel manifests or installed-commit proof rules. See [Skill2Env private task conversion](skill2env-authoring.md).

## Pin move history

Current pin: `9d35ad55e0408c1c8e9632e033050d95f2a9a240` (`2027-01-02`, `patched/v0.32.0`, `STA-2160`): the fork's patches replayed onto upstream v0.32.0. [Harbor fork pin history](harbor-fork-pin-history.md) says what the move changes for GE. The pin before it, `61b1e1b2bd14ceb5e29ad49165d976e6804eb564` (`2026-12-30`, `patched/v0.28.0`, through `harbor-patches#156`, `#158` and `#157`, off `c3ed93c3`): usage and cost accumulate across context-clear sessions for Grok Build and Antigravity (`#156`), Codex and Pi (`#158`), and Claude Code, whose cost is summed by session id, with a session that has calls and no result left unknown (`#157`). The pin before it, `c3ed93c3f929eea97e677164ef53fa744bcdcb7b` (`2026-12-26`, `patched/v0.28.0`, through `harbor-patches#153` and `#155`, off `cc4cacec`): cancelled-run cleanup commands with no timeout get a 60 s deadline (`#155`), Codex/Antigravity stream disconnects map to `ApiConnectionClosedError`, Claude weekly and 5-hour limits map to `ApiUsageLimitError`, and single-turn zero-token Antigravity Gemini filter blocks raise `AgentSafetyRefusalError` (`#153`, `STA-1519`). The pin before it, `cc4caceca7dcbfc393be3259daa95d1e69bd2b26` (`2026-12-25`, `patched/v0.28.0`, through `harbor-patches#152`, off `224266b2`): container records work on Alpine, antigravity-cli and grok-build hold their sign-in file in the container only during `run()`, and a routed Grok model with a chosen effort names its effort levels (`#150`); `#151` and `#152` change only the fork's review tooling. The pin before it, `224266b20bc8e458f35bd9a278895037fd16adab` (`2026-12-23`, `patched/v0.28.0`, `harbor-patches#149`, off `a97c9a32`): collectors accept GNU tar’s changed-file warning while validating the archive. The pin before it, `a97c9a3266c7759d4a9baa78c9ff720f04d49f55` (`2026-12-23`, `patched/v0.28.0`, `harbor-patches#148`, off `5dc6e129`): a folder artifact keeps its own relative symlinks on the way to a separate verifier. The pin before it, `5dc6e1290a03313edb733d2bd51ac6c0108ad9b1` (`2026-12-19`, `harbor-patches#136`–`#146`, off `1bf9a50b`): codex and opencode skip the distro Node install on glibc images (`#146`), with verifier resource usage (`#136`), continuation on tool-free stops (`#140`), egress denylist revocation (`#138`, `#141`), link-safe trial reads and downloads (`#143`, `#144`), unknown Claude Code cost on incomplete usage (`#142`) and analyze without container state (`#145`). The one before that, `1bf9a50bbd3da6c0056a812df99aa3a7f69d9cbf` (`2026-12-08`, `harbor-patches#135`, off `41ce858c`), started muse-code on a task that ships skills and installed it on an allowlist task. Before that, `41ce858c4c04a070e1ca73137f81e3fb638b5004` (`2026-12-07`, `patched/v0.28.0`, `harbor-patches#128`–`#134`, `F-agent-token-gap` / `STA-521`, off `463b2365`), fixed missing token/cost reporting and ATIF trajectory emission across `swe-agent`, `hermes`, `mcode`, `vibe`, `aider`, and `openclaw` (`#128`), `LITELLM_MODE=PRODUCTION` (`#132`), Claude Code step total fallback and unknown resumed Claude cost (`#131`, `#133`), `EgressPolicyFatalError` fail-closed step-reward handling (`#129`), and confined host log/verifier I/O plus `VerifierOutputParseError` on non-UTF-8 reward files (`#130`, `#134`). The one before that, `463b2365a3356bed0cef00eddc23f1dc290905a9` (`2026-12-06`, `harbor-patches#127`, `patched/v0.28.0`, `F-agent-install-drift`), fixed install drift across `hermes`, `openhands`, `trae-agent`, and `kimi-cli`. See [harbor-fork-pin-history.md](harbor-fork-pin-history.md).

Earlier dated pin-move narratives (2026-10-29 through 2026-12-02) live in [Harbor fork pin history](harbor-fork-pin-history.md).

## 2026-12-05 sidecar rollout for `#122`

The pin moved to `38fc06e7` on 2026-12-04, but the published
`GE_GCPBATCH__EGRESS_SIDECAR_IMAGE` (`harbor-egress-sidecar:main`) was still the
2026-11-02 build: index `sha256:18c1dc762fc435a012a3e7027a2951602571e58c6fed7ee3ad721988162bb7cf`,
linux/amd64 `sha256:b54cb9f7471092d1b5c53063179260c9d305d5bf9bafd9f974aa959ab4a74e93`.
That image has no `/usr/local/bin/egress-proxy`, and its entrypoint still used
`gost`, so `#122`'s allowlist fix was not live even though the pin was.

The sidecar was rebuilt from `a3dc0410` with
`scripts/build_egress_sidecar_image.py --image-version main` and pushed as index
`sha256:9eb8fd7531f06904acf32f0032694a376e7262c91057c43f72b9d610b9ab4575`
(linux/amd64 `sha256:a415ed56dcd3186f33610a4da9239366833db48bf2b2dfa537ba16ca81be7dab`).
The image check found `/usr/local/bin/egress-proxy` and an entrypoint that invokes
it. Production smoke jobs all recorded the new index digest in their batch job
`image_digests`: a no-network task (`5847cf5a`, trial `6a705fbe`, reward 1.0), an
allowlist task (`a9983d6f`, trial `98179ad4`, reward 1.0), and a public task
(`c69dbcb0`, trial `39c10fb8`, reward 1.0). One public task (`1ec7dd95`, trial
`c191b4df`) failed in verifier artifact collection with
`RewardFileNotFoundError` after `docker compose cp` could not find
`/harbor/rewardkit`. Its verifier phase is an allowlist, so the sidecar is in
that path, but the same task failed with the same error on the old image
(`c89553fb` on 2026-11-29 and `81ef18bd` on 2026-11-30, both sidecar
`18c1dc76`), and a rerun on `f91f10fb` (`52fd5d4a`) reproduced it. The failure is
therefore in verifier artifact collection, not the rebuilt sidecar. Across
`17,359` retained trials, `686` carry `RewardFileNotFoundError`; the 24 hours
before the rebuild had no finished trials, and the five since include the two
above. A second public task (`c69dbcb0`, trial `39c10fb8`) passed. The smoke
route was `claude-code` / `anthropic/claude-haiku-5-5` at medium effort through
`anthro_4_2_api`. The old index remains the rollback target.

