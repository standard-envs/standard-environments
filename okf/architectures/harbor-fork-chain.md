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
timestamp: "2026-10-11T17:38:32Z"
status: stable
sources:
  - "packages/ge-core/pyproject.toml"
  - "packages/ge-core/src/ge_core/harbor/pin.py"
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
`ge_core/harbor/pin.py` reads that declaration from ge-core's installed
metadata, refuses a branch or tag, and refuses entries that name two commits.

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
toolchain, and `build_hosted_image._stage_control_plane()` for the control
plane. Two separate builds at `104d81c8` produced the same `harbor` wheel: the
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
3. If the new Harbor adds a file to its egress sidecar context
   (`harbor-docker-egress-control-sidecar/`), add a `COPY` for it to
   `images/egress-sidecar/Dockerfile`; the pinned fork carries `bin/dns-snoop` (added by #21 at `2b214569`), and
   `test_gcp_batch_egress` asserts the context and the Dockerfile COPY lines list the same files.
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


## 2026-11-16 pin move for refusals that score 0

The pin moved from `5c21e3b6` to `efd01db7`, the head of `patched/v0.25.0` after
harbor-patches#99. Upstream's base did not move, and `packages/rewardkit` is identical at both
commits.

- #99, error policy: the `agent_refused_task` row (`AgentSafetyRefusalError`,
  `ContentPolicyViolationError`) is now `grade=False`, and `ErrorPolicy.ungraded_reward` is 0 for
  it. Harbor skips the verifier for a trial whose agent refused and records
  `verifier_result.rewards == {"reward": 0}` (`ungraded_verdict` in `trial/verification.py`).
  In a multi-step trial the refused step scores 0 and ends the trial. A regrade does the same from
  the source record's agent-phase exception, for one step or many, so a split agent phase also
  records the 0. Before #99, `AgentSafetyRefusalError` (a `NonZeroAgentExitCodeError`, one of
  `GRADED_AGENT_ERRORS`) was recorded and the verifier graded what the agent left.
- #99, Claude Code: the CLI writes a stream-json `model_refusal_fallback` event when the
  requested model refuses and it continues with another model. Harbor's Claude Code agent now
  raises `AgentSafetyRefusalError` on that event, so the fallback model's work is no longer graded
  under the requested model. A run that timed out after the event is recorded the same way. After
  the logs sync, `Trial._record_refusal_behind_timeout` asks the agent `refused_in_logs()`, which
  Claude Code answers from the synced `claude-code.txt` and every other agent answers False. The
  installed-agent error classifier's free-text needles (phrases it matches in the agent's output)
  no longer skip `AgentSafetyRefusalError` when that output has `model_refusal_fallback` and not
  `model_refusal_no_fallback`.
- `packages/ge-core/tests/test_harbor_pin_refusals.py` gains
  `test_the_pinned_harbor_scores_a_refusal_0_without_its_verifier`. It runs the installed
  `SingleStepTrial._run_agent` and `_run_verifier` with a real Claude Code agent and a stub
  verifier that would award 1. A live refusal, and a timeout whose synced stream holds the
  fallback event, each record `AgentSafetyRefusalError` and score 0 without the verifier being
  called. A timeout with no fallback event is still verified; that case is the control. On
  `5c21e3b6` the two refusal cases fail (graded 1, and recorded as `AgentTimeoutError`) and the
  control passes. Multi-step trials and regrade are covered by the fork's own suite, not here.
- It also gains `test_the_pinned_claude_code_raises_the_refusal_when_its_run_ends_after_one`,
  which runs the installed `ClaudeCode.run` against an environment whose CLI prints the fallback
  event and exits 0. The run raises `AgentSafetyRefusalError`, and without the event it ends
  normally. On `5c21e3b6` the refusal case does not raise and the control passes.

What changes for GE:

- A refused trial has Harbor's 0. Ingestion labels it scored with the reason `refusal` when every
  exception recorded on the trial counts its reward (`refusal_scored_zero`,
  general-environments#2066).
- The launch snapshot (`harness_launches.json`) does not change.
- Not verified: no platform trial has run on this pin. The trials stored before it keep the grade
  they were given until they are repaired.

## 2026-11-13 pin move for judge refusals, a Codex home and a task preload under Claude Code

The pin moved from `3ed8058c` to `5c21e3b6`, the head of `patched/v0.25.0` after
harbor-patches#98. Upstream's base did not move and `harbor_update.py pin` lists no breaking
upstream entries. `packages/rewardkit` is not identical this time: `judges.py` changed, and the
version is still 0.2.4.

- #98, patch `rewardkit-anthropic-refusals`: a routed LLM judge on an Anthropic model failed two
  ways and the reward went unscored.
  - A batched rubric part is one strict response schema with a property per criterion, and
    Anthropic refuses one of about 25 ("The compiled grammar is too large"; the fork measured 24
    on Haiku 5.5). A refused part is now graded as two requests on the same files, each split again
    while it is still refused. Scores keep the criteria's order, so a trailing guard stays last,
    usage sums over the accepted requests, and the output gains a `first .. last` heading per
    half. A single refused criterion still raises, and so does any other bad request.
  - A criterion with no files and no trajectory sends only the system prompt, which LiteLLM
    refuses for Anthropic ("requires at least one non-system message"). The request is sent again
    with one user turn after that refusal and not before, so a provider that accepts it gets the
    same request as before.
- #98, patch `codex-home-fallback`: root makes Codex's home under `/installed-agent` and hands it to
  the agent. A task that makes `/installed-agent` private to root (mimo-general's `setup.sh` runs
  `chmod 700 /installed-agent`, and its agent is uid 500) left the agent no way in, and
  `mkdir -p "$CODEX_HOME"` failed. After root makes the home, the agent is asked whether it can
  enter it; when it cannot, root removes that home and makes `/tmp/codex-home` afresh, and the run
  uses it for `CODEX_HOME`, `config.toml`, the session sync and the root cleanup. Every other task
  keeps `/installed-agent/codex-home`, with one more read-only exec per run. ACP mode is unchanged.
- #98, patch `claude-code-task-preload`: WildAWM freezes the agent's clock with `LD_PRELOAD` and
  `FAKETIME` in `[environment.env]`. The dependency step and the installer now run with
  `SETUP_EXEC_ENV` (see `setup-clear-task-preload` below, which covered agy and Grok), so curl no
  longer refuses every certificate. Claude's own binary exits at start under libfaketime, so when
  the task sets `LD_PRELOAD` it runs with the variable cleared, and the task's `LD_PRELOAD` and
  `FAKETIME` reach the commands it launches through the `env` block of
  `$CLAUDE_CONFIG_DIR/settings.json`. A value the operator set for the agent outranks the task's,
  and a task without `LD_PRELOAD` runs the same commands with the same env.
- `packages/ge-core/tests/test_harbor_pin_refusals.py` runs the installed Harbor on each rule:
  `test_the_pinned_rewardkit_grades_a_part_too_large_for_one_grammar_in_halves` (25, 49 and 58
  criteria against a provider that refuses more than 24, so a refused half splits again; every
  criterion is graded once and in order, and usage sums the accepted requests),
  `test_the_pinned_rewardkit_retries_a_system_only_refusal_with_a_user_turn`,
  `test_the_pinned_codex_uses_tmp_when_the_agent_cannot_enter_installed_agent`
  and `test_the_pinned_claude_code_runs_clear_of_a_task_preload_and_its_tools_get_it`. Three
  controls keep the old behavior pinned: any other bad request is not split, and a task with no
  `LD_PRELOAD` (absent or empty) gets no settings file. The six rule cases fail on `3ed8058c`
  and the controls pass on both.

What changes for GE:

- A routed Anthropic judge on a rubric part of 25 or more criteria, or on a criterion with no
  files, scores instead of failing. GE's own graders are not rebuilt by this move: the run-analysis
  and benchmark-builder evals vendor the RewardKit 0.2.4 wheel built at `9aa40e3f`, which does not
  carry #98's judge change, so those graders keep the old judge until their wheel is rebuilt.
- The launch snapshot (`harness_launches.json`) gains one read-only exec, Codex's home probe, in
  each of its three cases (`codex | openai`, `codex | gateway`, `codex | gateway | routed`); no
  other command, env or config in any case changed, and no Claude Code case did.
- Not verified: no platform trial has run on this pin, so the judge fix is proven end to end only
  by a platform regrade after the move merges. #98's own evidence is the fork's unit suite.

## 2026-11-12 pin move for the mounted-read race and the verifier hand-back

The pin moved from `6eec8148` to `3ed8058c`, the head of `patched/v0.25.0` after
harbor-patches#95 and harbor-patches#96. Upstream's base did not move, and
`packages/rewardkit` is identical at both commits.

- #95: Terminal-Bench 4.1's `test.sh` runs `install -d -m 700 -o root -g root /logs/verifier`.
  With `auto_mounting` on a non-root Linux host the verifier's reward read then raised
  `PermissionError`, because ownership was only restored at `stop()`. The verifier now calls
  `BaseEnvironment.prepare_path_for_host("/logs/verifier")` for a mounted verifier dir after the
  test script and before it reads the reward. The method defaults to `prepare_logs_for_host`, so
  an environment that overrides only that keeps working; Docker and Apple Container chown just
  the given path. `GuardedDockerEnvironment` and its two subclasses override neither hook, and
  inherit `writable_host_mount_paths` (below) too.
- #96, patch `artifact-mount-toctou` (harbor-patches#94): #93's containment check runs before
  the access, and with `auto_mounting` the main service is still running while Harbor collects
  and between the steps of a multi-step trial, so a process the agent left behind could swap a
  component of the mounted `/logs/artifacts` for a link between the check and a host-side write
  or read.
  - Writes: `BaseEnvironment.writable_host_mount_paths()` lists the writable bind-mount sources.
    Collection writes nothing under one of them, or at a path that holds one. The exception is
    the mount's own copy of a main-service entry's source, which is recorded from the host with
    nothing copied (`exclude` is recorded, not applied). Any other entry there, a `destination`
    under `logs/artifacts` or a sidecar `source` under `/logs/artifacts`, is recorded `failed`.
  - Reads: the upload to a separate verifier reads such a mounted entry through
    `copy_via_tar_nofollow`, which opens every component below the artifacts dir with
    `O_NOFOLLOW`, each relative to the one before it. A component swapped for a link, or removed,
    raises `PathChangedError` and the entry is skipped with a warning. Any other `OSError` (a
    full disk, an I/O error, too many open files) fails the trial, which is retried, instead of
    the verifier grading without its input. An entry collection refused is skipped at the upload
    too, so what the agent left at its host path never reaches the verifier as the declared
    source.
  - A host without the no-follow walk (Windows) sends a separate verifier no mounted entry, at any
    step. GE's hosts run Linux.
- In `packages/ge-core/tests/test_harbor_pin_artifacts.py`, `test_the_pin_skips_a_swapped_mounted_entry_and_fails_on_a_host_fault`
  (the entry or its parent swapped for a link, and a full disk), `test_the_pin_refuses_an_entry_written_inside_the_agents_mount` (a destination and a sidecar source
  under the mount), `test_the_pin_refuses_an_entry_written_inside_a_second_writable_bind_mount` (a
  destination under a second mount the environment lists),
  `test_the_pin_sends_a_verifier_no_mounted_entry_where_the_host_cannot_walk` (the walk flag
  forced off, so it runs on every platform) and
  `test_the_pin_hands_a_mounted_verifier_dir_back_before_the_reward_is_read` run
  the installed upload, collection and verifier. Two more run the inherited `writable_host_mount_paths`
  and `prepare_path_for_host` on a real `SourceDockerEnvironment` with the Docker calls stubbed
  (the chown inside a container is not run). A later replay that loses #96 or #95 fails at the pin
  move; each of these fails on `6eec8148`.

What changes for GE:

- A task whose declared artifacts lie outside `/logs/artifacts` and its convention entry is
  unchanged. A scan on 2026-11-12 of the first task of each of 330 local bundles (321 declare
  artifacts, 637 entries) found no entry the refusal would hit. `biabench`, `deep-swe-1-1`,
  `swe-residual` and `testprism` declare a source under the mount, which is recorded from the host
  as before.
- A task whose `destination` falls under `logs/artifacts`, or whose sidecar `source` is under
  `/logs/artifacts`, still loads, but that entry ends `failed` and reaches no verifier. This holds
  wherever Harbor runs with `auto_mounting`, which GE's local runner sets on every Docker
  environment it names.
- At `3ed8058c` textarena (`guessthenumber-v0`), gitlab-tasks (`add-followed-users-to-new-repo-seed0`)
  and erpnext-tasks (`create-user-email-first-last-seed0`) each scored nop 0 and oracle 1 on beast,
  run with `auto_mounting` and nop and oracle as separate jobs.

## 2026-11-12 pin move for restored rewards and artifact paths

The pin moved from `27daba73` to `6eec8148`, the head of `patched/v0.25.0` after
harbor-patches#91 and harbor-patches#93. Upstream's base did not move.

- #91, patch `keep-restored-reward`: Harbor 0.25 deletes `reward.txt` and `reward.json` from
  `/logs/verifier` before every verify (upstream #3692), after a separate verifier has had the
  task's declared artifacts restored into that directory. A task that collects its reward on a
  sidecar and passes it in as an artifact lost it and ended `RewardFileNotFoundError`:
  textarena, erpnext-tasks and gitlab-tasks scored nop 0 and oracle 1 on 0.24 and were NOT
  SCORED on 0.25. Lint's `artifact-log-overlap` also lists apex-swe (the same shape, not run),
  dolphinbench (not run), and hera-bench and thinkingbox-bench, which grade a record from
  `/logs/verifier` and scored on 0.25 without the patch.
  The built-in verifier now keeps a reward path that a sidecar entry restored, and removes every
  other reward file as before. A custom verifier is not handed the argument.
- What "restored by a sidecar" rests on. The trial labels each restored path with the service
  whose collection wrote its host copy, read from the collection record
  `artifacts/manifest.json`, and keeps only a sidecar's path that no main-service entry restored
  onto, into or over (`sidecar_only_paths`). The agent writes its own container, so a reward
  from there is never kept. Every row a collection writes now carries `provenance: 1`
  (`PROVENANCE_VERSION` in `harbor.models.trial.artifact_manifest`); a row without it says
  nothing about who wrote the bytes, so its copy counts as the main service's and a reward in it
  is removed, as on upstream 0.25. An unreadable manifest reads as empty with the same result.
  The manifest is now a trust input, so no artifact may land on it: a destination that names it
  in any spelling (`./manifest.json`, another letter case, anything below it), or a source that
  maps onto it with no destination, is rejected when the task loads.
- #93, patch `artifact-double-slash-escape`: a source or destination with two leading slashes
  (`//etc/passwd`, `//manifest.json`) mapped to a host path outside the trial's artifacts
  directory, because `PurePosixPath` keeps `//` as an anchor of its own. Any part made only of
  slashes is a root now, a Windows host reads a backslash as a separator, and every resolver
  that joins a task path onto the artifacts directory ends in `contained_host_path`, which
  refuses a result outside it. With `auto_mounting` (GE's local runner sets it) the agent's
  `/logs/artifacts` is a host bind mount, so a link it plants there can point out of the trial;
  `contained_host_path` now resolves the path first, collection records a refused entry
  `failed`, the verifier upload skips it with a warning, and regrade reports a coverage problem
  or a `RegradeError`. The check runs before the access, so a process left running in the main
  service can still swap a path component afterwards (harbor-patches#94, open at that pin; closed by #96 at `3ed8058c`).
- The collection manifest has one name. `ARTIFACT_MANIFEST_FILENAME` lives in
  `harbor.models.task.artifact_paths` and the handler's private `_MANIFEST_FILENAME` is gone.
  `ArtifactHandler._write_manifest` takes the earlier rows as its second argument and stamps
  the new ones, so two API test fixtures that called it changed. GE imports neither name.
- Where the manifest lives. The host writes `artifacts/manifest.json` after each collection pass
  and reads it before any copy. With `auto_mounting` the main service sees only the bind mounts
  of `artifacts/logs/artifacts` and `verifier/`, so its code cannot write the manifest or a
  `provenance` key through them. The routes to it that the fork knows of are a link the agent
  plants (refused by `contained_host_path`) and the swap race of harbor-patches#94 (open at that pin; closed by #96 at `3ed8058c`).
- `packages/ge-core/tests/test_harbor_pin_artifacts.py` runs the installed Harbor on the four
  rules GE's trust in a collected reward rests on, so a later replay that loses one fails at the
  pin move: a sidecar's restored reward is kept and a main-service overlap is not, a row counts
  only with `provenance`, no artifact may land on `manifest.json`, and a `//` source or a planted
  link stays under the artifacts dir. Every case fails on `27daba73`. Windows paths, regrade
  reporting and the verifier upload's refusal stay with the fork's own tests
  (`tests/unit/test_verifier.py`, `test_regrade_artifact_symlinks.py`, `test_trial_artifact_symlinks.py`).

What changes for GE:

- A task whose sidecar restores the reward into `/logs/verifier` scores on 0.25 again. At
  `6eec8148` textarena (`guessthenumber-v0`) and erpnext-tasks
  (`create-user-email-first-last-seed0`, run with `auto_mounting`, which its compose file
  needs and GE's local runner sets) scored nop 0 and oracle 1 on beast. gitlab-tasks
  (`add-followed-users-to-new-repo-seed0`) did at `ca95da1f` and `645573e6`, the fork heads
  of #91 and #93.
- Regrading a trial collected before this pin loses a sidecar's restored reward, because its
  manifest rows carry no `provenance`. That is fail-closed and matches upstream 0.25, and the
  previous pin lost it too. On beast, `harbor trial regrade` of a textarena trial collected at
  `6eec8148` kept its 1.0, and one collected on 0.24 (first scored 1.0) ended
  `RewardFileNotFoundError` at `6eec8148` and at `526f8804`.
- A task that asks `manifest.json` or a path under it as an artifact destination no longer
  loads. A manifest row now has a `provenance` key; `human_review_artifacts` and
  `trial_artifacts` read rows by name and ignore the key
  (`test_saved_native_result_and_current_harbor_collection_writer` and
  `test_refused_collected_outputs_do_not_spend_member_quota` write rows through Harbor's own
  writer and check it).

## 2026-11-11 pin move to Harbor 0.25

The pin moved from `72b84efc`, the last head of `patched/v0.24.0`, to `9aa40e3f`, the head of
`patched/v0.25.0`: upstream Harbor 0.25.0 and RewardKit 0.2.4 with the fork's patches replayed onto
them (harbor-patches#86, 83 patches in, none dropped) and patch `model-name-aliases`
(harbor-patches#87). `patched/v0.25.0` is now the fork's default branch.

Upstream deleted `harbor.agents.model_connection`, which the fork's `scoped-model-credentials`
patch had edited. The patch's rules now live in upstream's `harbor.llms.litellm_config` and
`harbor.agents.agent_auth_resolution`: a trial's scoped key, AWS identity or Vertex identity is
never completed from the Harbor process's own environment, and a partial or blank one is refused.

`model-name-aliases` restores two readings 0.25 lost. Upstream now parses model names with
LiteLLM and leaves a name whole when LiteLLM cannot place its prefix. The fork reads `google/x`
as `gemini/x`, and the agy adapter takes the last segment of a name with no provider, so
`antigravity/<id>` reaches `agy --model` as `<id>`.

What GE changed to follow the pin is in "Harbor 0.25 pin" in
[harbor-harness-matrix.md](harbor-harness-matrix.md). The three pin lines and the lock moved
with `mise run harbor:pin`; `HARBOR_PINNED_VERSION` is `0.25.0`.

## 2026-11-11 pin move for gateway routes

The pin moved from `9aa40e3f` to `526f8804`, the head of `patched/v0.25.0` after
harbor-patches#89 and harbor-patches#88.

- #89, patch `step-setup-no-agent-work`: the oracle agent keeps its own step counter, and a
  step whose agent was skipped now advances it, so the oracle no longer runs the skipped
  step's solution for the next step.
- #88, patches `claude-code-gateway-model` and `kimi-code-gateway-model`: Harbor 0.25 reads
  the first segment of every model name as a provider and drops it. When the run supplies its
  own endpoint, both adapters now send the model name whole, as through 0.24, because a
  gateway key allows one exact alias. OpenRouter's own endpoint still gets Claude Code the
  slug without `openrouter/`.
- #88, patch `goose-openai-host`: Harbor 0.25 copies an OpenAI base URL into goose's
  `OPENAI_HOST`, and goose appends `v1/chat/completions`. The host now drops the `/v1` the
  base URL ends in.

Real gateway trials found the three route breaks after `9aa40e3f` was released; the results
and GE's wider launch snapshot are in "Harbor 0.25 pin" in
[harbor-harness-matrix.md](harbor-harness-matrix.md).

## 2026-11-11 pin move for the `[ge]` table in lint

The pin moved from `64be9814` to `27daba73`, the head of `patched/v0.25.0` after
harbor-patches#92, new patch `lint-ge-table`. `harbor lint` reported GE's own `[ge]` profile
table as `unknown-config-field`, because `TaskConfig` has no `ge` field, so no GE task could lint
clean and Harbor checks' lint line could never pass. `harbor/lint/task.py` now lists `ge` in
`EXTENSION_TABLES` as a free-form table; a misspelt `[gee]` is still `unknown-config-field`, and a
`ge` value that is not a table is `invalid-task-config`. Loading and running are unchanged:
`TaskConfig` already ignored `[ge]`. Upstream's base did not move.

## 2026-11-11 pin move for Harbor checks

The pin moved from `526f8804` to `64be9814`, the head of `patched/v0.25.0` after
harbor-patches#90. That PR is a fix to patch `analyze-absolute-result-path`. The patch had
changed both output prompts to "Write your result to {result_filename} (that exact absolute
path ...)", but only analyze passed an absolute path. `harbor check` still passed the bare
`check-result.json`, so on 2 of 3 Harbor-checks runs the checker wrote `/check-result.json`,
and Harbor, which collects only `/app/check-result.json`, returned no result. Check now passes
`<workdir>/check-result.json`. Upstream's base did not move, and the pin changes no run's
agents, images or grading.

## 2026-10-31 pin move for dependency folders

The pin moved from `e8d60a56` to `4402459d`, the head of `patched/v0.24.0` after harbor-patches PR
68 merged. `artifact-dependency-exclude`: a directory artifact leaves `node_modules`, `__pycache__`,
`.pytest_cache`, `.mypy_cache` and `.ruff_cache` out, and a separate verifier keeps its image's copy
of them when its target is emptied. The manifest keeps recording only the task's declared `exclude`,
so runs stored earlier still regrade. A pack that fails copies the folder whole, and Windows
environments keep the old behavior.
`test_the_pin_leaves_dependency_folders_out_of_directory_artifacts` in
`packages/ge-core/tests/test_harbor_pin.py` reads the installed Harbor, so a later replay that loses
this fails at the pin move.

## 2026-11-07 langgraph gateway patches

harbor-patches branch `langgraph-gateway`, off `patched/v0.24.0` at `1924151c`, held two
patches that the `langgraph` plugin harness relies on; harbor-patches PR 79 merged them and the pin moved to `60847aaa`.
`langgraph-gateway`: the LangGraph agent declares a passthrough `MODEL_CONNECTION`, so the key
and base URL a run config (`--ae`) gives for the model's provider reach the runner under their
standard names and win over the host's environment; a bare gateway alias is addressed in the
one protocol the run config's own base URL names (`anthropic:` or `openai:`); and the Python
runner reads `--graph` and `--graph-path` from `langgraph.json` when they are not given.
`langgraph-atif`: `populate_context_post_run` reads the `summary.json` beside `result.json`
(size-capped, type-checked), so a conversion built from the logs alone reports the answer and
the callback usage, the subagent's calls included. `test_a_langgraph_run_converts_through_harbor_with_its_subagent_and_usage`
in `packages/ge-core/tests/test_plugin_exec.py` runs both through `plugin_exec.harbor_conversion`
and fails until the pin moves to a commit that has them. When it moves, re-derive the langgraph
rows of the harness registry and `okf/research/harbor-gateway-route-matrix.md`: the adapter now
forwards a base URL.

## 2026-11-09 pin move for steps with no agent work

The pin moved from `a60b4927` to `c85b1c7d`, the head of `patched/v0.24.0` after harbor-patches PR
81 merged. `step-setup-no-agent-work`: a step's `setup.sh` exiting 78 sets
`StepResult.agent_skipped`, and no agent starts for that step. Its artifacts, container record and
verifier still run, because a regrade needs every declared step on record. A task whose number of
agents depends on an earlier agent's answer, like the
[Open Code Review eval](open-code-review-eval.md), declares enough steps and skips the unused ones.
The platform's readers of step results share one rule, `ge_core.harbor.step_agents`, so a skipped
step is never a missing result: regrade (`agent_outputs_recorded`, `trial_policy.agent_output`), the
no-model-calls classifier, retained tokens, cost and trajectories, agent time on the leaderboard and
the observability page, the regrade cost check, and the human-review final boundary.

## 2026-11-09 pin move for verifier hosts

The pin moved from `c85b1c7d` to `36ead1fd`, the head of `patched/v0.24.0` after harbor-patches PR
82 merged. `verifier-extra-allowed-hosts`: a job's `verifier.extra_allowed_hosts` adds run hosts
to a verifier allowlist, in the separate verifier's environment baseline and in the verifier phase.
Public and offline verifiers keep their policy, and an empty list stays out of a stored trial
config. `local_runner` writes the judge's gateway host there, since a task cannot name it. The move
also carries `tool-error-extra` and `artifact-symlinks`, which merged to the fork after `c85b1c7d`.
`test_the_pin_lets_a_run_add_a_host_to_a_verifier_allowlist` in
`packages/ge-core/tests/test_harbor_pin.py` fails if a later replay loses the field.

## 2026-11-10 pin move for gateway judges on image rubrics

The pin moved from `36ead1fd` to `3e692109`, the head of `patched/v0.24.0` after harbor-patches PR
83 merged and the only commit between the two. Reward Kit's `_mapped_model_info` returns LiteLLM's
map entry for a judge model, or `None` when LiteLLM does not map it, and a gateway alias such as
the own-key `openai/byok/<provider>/<model>` judges is never mapped. `_validate_media_support`
now refuses image or audio input only for a mapped model that lacks it, so an unmapped model
decides for itself and an endpoint that cannot read images fails the call. Reward Kit 0.2.1 had
refused every image-bearing call to such a model, and the grade failed with exit 2. The
trajectory budget of an unmapped model is now that of a mapped model that declares no limit,
200,000 tokens less the 32,000 reserve, where it used to raise.
`test_the_pinned_rewardkit_sends_an_image_to_a_gateway_judge` and
`test_the_pinned_rewardkit_budgets_a_trajectory_for_a_gateway_judge` in
`packages/ge-core/tests/test_harbor_pin.py` run the installed Reward Kit, and both fail at
`36ead1fd`. `test_the_pinned_rewardkit_refuses_an_image_for_a_mapped_text_only_model` holds the
other side of the rule, a mapped model without vision is still refused, so it passes at both pins
and fails a replay that skips the check for every model.

## 2026-11-10 pin move for judge levels

The pin moved from `3e692109` to `c0d4f902`, the head of `patched/v0.24.0` after harbor-patches PR
84 merged and the only commit between the two. Reward Kit reads `REWARDKIT_JUDGE_EFFORT` over an
LLM judge's rubric `reasoning_effort`, and refuses a value outside LiteLLM's `REASONING_EFFORT`.
The claude-code judge passes `CLAUDE_CODE_MODEL_EFFORT` as `claude --effort`. The codex, agy and
claude-code rows in `judge_clis.py` state their level variable and levels, and one `row_effort`
check reads them. `test_the_level_selectors_are_the_pinned_rewardkits_own` in
`packages/ge-core/tests/test_judge_effort.py` imports the installed Reward Kit's
`JUDGE_EFFORT_ENV` and rows, so it fails at `3e692109` and whenever GE's selectors and the
pinned rows disagree.

## 2026-11-10 pin move for provider outages

The pin moved from `c0d4f902` (above) to `72b84efc`, the head of `patched/v0.24.0` after
harbor-patches PR 85 merged. Its tree is `c0d4f902`'s plus one patch. `provider-5xx-transient` adds two rows to `BaseInstalledAgent.ERROR_PATTERNS` for a
status a CLI prints after "API Error". `500` maps to `ApiInternalServerError`, and `502`-`504` and
`520`-`529` map to `ApiOverloadedError`. `501`, `505`-`511` and every 4xx stay `UnknownApiError`.
Before this, xAI's HTTP 525 ended four Grok runs on 2026-11-09 as `UnknownApiError`, and no retry
fired. GE maps the transient types to `provider_unavailable`
([run outcome classification](run-outcome-classification.md)).
`test_the_pin_reads_a_provider_outage_as_transient` in `packages/ge-core/tests/test_harbor_pin.py`
fails if a later replay loses the rows.

## 2026-11-09 pin move for offline verifiers

The pin moved from `60847aaa` to `a60b4927`, the head of `patched/v0.24.0` after harbor-patches PR
80 merged, and `pinned_clis.toml` moved `claude-code` from 2.1.296 to 2.1.319. The 65 committed
graders of the code-review, run-analysis and benchmark-builder evals were regenerated at 2.1.319.
`verifier-judge-cli-minimum`: a grader with no network could not download its pinned judge CLI, so
trials on images baking an older `claude-code` failed `judge_cli_stale`. When that check says stale,
the verifier now fetches the same digest-checked artifact on the runner, copies it into the
container, and runs the check again with `REWARDKIT_JUDGE_MIN_STAGED` naming the copy. If staging
fails, the original `judge_cli_stale` reason stands.
`test_the_pin_stages_the_judge_cli_for_a_verifier_with_no_network` in
`packages/ge-core/tests/test_harbor_pin.py` runs the installed verifier's check, so a later replay
that loses this fails at the pin move.

## 2026-11-05 pin move for the stale judge reason

The pin moved from `1d2f441c` to `1ce49a2d`, the head of `patched/v0.24.0` after harbor-patches PR
77 merged. `verifier-judge-cli-minimum`: Docker's exec merges stderr into stdout, so the reason
`judge_cli_minimum.py` prints on exit 3 reached the verifier on stdout with stderr empty, and every
stale judge on the docker and gcpbatch lanes failed its trial as a bare `judge_cli_stale`. The
verifier now reads stderr, then stdout, so the trial names the CLI, its version and the minimum.
`test_the_pin_keeps_a_stale_judge_reason_from_dockers_merged_output` in
`packages/ge-core/tests/test_harbor_pin.py` runs the installed verifier's check, so a later replay
that loses this fails at the pin move.

## 2026-11-04 pin move for the judge CLI minimum

The pin moved from `d8fa519c` to `1d2f441c`, the head of `patched/v0.24.0` after harbor-patches PRs
71, 72, 73, 75 and 76 merged (the branch also carries `93b63825`, the sldbench scoring change, and
PR 74, langgraph's ATIF trajectory with embedded subagent runs). Before
`test.sh`, Harbor's verifier runs `judge_cli_minimum.py` in the grading container through the same
exec, user and env as `test.sh`, whatever the image bakes: a judge CLI below
`REWARDKIT_JUDGE_MIN_VERSION` is replaced by the pinned artifact for the container's `uname -m`
(`REWARDKIT_JUDGE_MIN_ARTIFACTS`, a JSON object of `url`, `digest` and `member` per architecture,
`arm64` and `amd64` read as `aarch64` and `x86_64`; off Linux none matches)
once its sha256 or sha512 matches and the staged binary reports the minimum. A machine with no
pinned artifact, or a failed install, fails the trial with `judge_cli_stale: <cli> <found> is below
the minimum <min>` instead of a missing reward file. Harbor reads the pins only from the job's
`verifier.env`, where `_credential_channels` puts them from `pinned_clis.toml` for every CLI judge
(each `linux-*` artifact); a task's or step's own pins are dropped. rewardkit's
`enforce_judge_minimum` (`rewardkit/judge_minimum.py`) holds the selected judge the same way inside
graders that use it. `LITELLM_DROP_PARAMS=true` is injected for every verifier alongside it.
`test_the_pinned_rewardkit_holds_the_judge_cli_to_the_minimum` and
`test_the_pinned_rewardkit_installs_the_digest_checked_artifact` in
`packages/ge-core/tests/test_harbor_pin.py` run the installed rewardkit, so a later replay that
loses this fails at the pin move.

## 2026-11-02 pin move for SRV targets

The pin moved from `4402459d` to `d8fa519c`, the head of `patched/v0.24.0` after harbor-patches PR
69 merged. `egress-snoop-srv`: the egress sidecar's `dns-snoop` admits the addresses of a host an
allowlisted name's SRV record names. apt asks for `_https._tcp.deb.debian.org` first and connects to
the host that record names, `debian.map.fastly.net`, which no allowlist lists, so the sidecar refused
it, apt held the address as bad, and its fallback to `deb.debian.org` reached the same address and
gave up. Every first apt run behind a fresh sidecar failed on an allowlist naming `deb.debian.org`,
which an agent install reports as `NetworkConnectionError`. gost still decides by hostname, so the
admitted host cannot be reached under its own name.
`test_the_pin_admits_the_host_an_allowlisted_srv_record_names` in
`packages/ge-core/tests/test_harbor_pin.py` reads the installed Harbor, so a later replay that loses
this fails at the pin move.

## 2026-10-31 pin move for GPU sidecars

The pin moved from `e2212a50` to `e8d60a56`, the head of `patched/v0.24.0` after harbor-patches PR
67 merged. `docker-gpu-service-label`: a task service labelled `harbor.gpu` shares the GPUs the task
reserves for `main`. Our PR 22 first added the label; upstream's #3504 then added a reservation for
`main` only, and the label did not survive the move to v0.24.0. worldauditbench-threejs keeps its
renderer in a `world` service beside the agent, so on a T4 VM it fell back to llvmpipe, one view took
200 to 1500 seconds, and agents ended with empty reports graded 0.
`test_the_pin_keeps_gpus_for_a_labelled_sidecar` in `packages/ge-core/tests/test_harbor_pin.py` reads
the installed Harbor, so a later replay that loses this fails at the pin move.

## 2026-10-31 pin move for stdbuf

The pin moved from `7661e47a` to `e2212a50`, the head of `patched/v0.24.0` after harbor-patches PR
66 merged. `stdbuf-at-setup`: 25 agent files pipe `run()` through `stdbuf`, only 9 agents asked for
`coreutils`, and a busybox image has no `stdbuf`, so Antigravity failed there with exit 127.
`setup()` now ensures `coreutils` for every agent before `install()`. It does nothing when `stdbuf`
exists, and an install that fails is logged and setup goes on.

## 2026-10-30 pin move for long prompts and agy platforms

The pin moved from `319558c5` to `7661e47a`, the head of `patched/v0.24.0` after harbor-patches
PRs 64 and 65 merged. `long-prompts`: a prompt past the 128 KiB limit on one Linux argument failed at
`docker exec` before the agent started, on every harness but Codex. It now goes through a file:
Grok reads it with `--prompt-file`, Antigravity as one `stream-json` turn on stdin, and Claude Code
through its stdin pipe. `gemini-cli` keeps its inline prompt, because no Gemini sign-in was available
to probe its stdin route. `agy-unrecorded-platform`: a platform with no recorded digest installs
unchecked and prints `no recorded digest`, because a group retry copies its source job's
`version_digests` and cannot gain one. GE's sync adds the platform to a recorded release, so a
fresh launch reads it from the stored artifact. `grok-background-exit`: when a model leaves a
server running, grok waits 600 seconds after the turn, stops it and exits 1. That now counts as a
finished run and goes to the verifier, because an `ERROR_PATTERNS` row maps grok's own last output
line to `BackgroundWaitRanOut`; any other exit still fails.

## 2026-10-30 pin move for regrade links

The pin moved from `38590588` to `319558c5`, the head of `patched/v0.24.0` after harbor-patches
PRs 62 and 63 merged. `regrade-keeps-links`: a single-step regrade now copies recorded links as
links, where it copied them as regular files, so a directory artifact with `node_modules/.bin`
links reaches the verifier intact. Upstream `dd881575` turns recorded links into files instead,
so an update onto that release must keep this patch's behavior. PR 62 moved the cybergym adapter
to Harbor's allowlist. It landed as a squash with no `Patch:`, `Why:` or `Proof:` trailers, so
`scripts/harbor_update.py` refuses `ba2e8078` until the next update rewords it.

## 2026-10-30 pin move for agent files, nvm and shared judges

The pin moved from `d8986f94` to `38590588`, the head of `patched/v0.24.0` after harbor-patches
PRs 60 and 61 merged by rebase. It adds four patches. `agent-file-owner`: a task with no `[agent] user` on
a non-root image now gets its uploaded credentials and configs chowned to the image's own user
(`_agent_file_owner` asks `id -u`), where before they stayed root-owned and codex sent no bearer.
`nvm-default-and-prefix`: `nvm_load_snippet` selects the default Node, so an image with its own
nvm Node finds the agent, and the installer recovers from a `~/.npmrc` `prefix` with
`nvm use --delete-prefix`, which removes that line inside the trial container only when nvm
refused.
`rewardkit-serialized-shared-judge`: agent judges sharing a workspace are no longer refused when
`--max-concurrent-agent 1` already keeps them from overlapping. `rewardkit-claude-api-safe-schema`:
the Claude judge renames schema property keys the API rejects and restores them in its output.


## 2026-10-29 pin move for the run-group fixes

The pin moved from `8b4b2d46` to `d8986f94`, the head of `patched/v0.24.0` after harbor-patches
PR 59 merged by rebase. The branch had advanced to `e1f82a6a` (verifier preflight skips a
disabled verifier, nvm installs under `$HOME/.nvm`, codex npm cache and stdin staging, egress
elements that do not expire). PR 59 adds `declared-workdir-created`: a workdir the image lacks
is made mode 777 so a non-root agent can write it, retried after a failed mkdir. It also adds
`codex-auth-diagnostic`, which logs auth.json presence and age, never values.

## 2026-11-05 pin move for agy and Grok on tasks that change their own container

The pin moved from `1ce49a2d` to `1924151c`, the head of `patched/v0.24.0` after harbor-patches PR
78 merged. The WildAWM fork `844f1c-d9-m1` failed all ten of its agy and Grok trials for three
independent reasons, while codex passed. All three fixes are in Harbor, and the task is unchanged.

`agy-cli-adapter`: WildAWM maps `github.com` to a local site, so the pinned agy download inside the
container got a clean 404 from a fake GitHub. Harbor now probes the container's platform, downloads
the release on the host, checks its digest, uploads the archive and unpacks it as the agent, so a
task's network and clock cannot affect the install.

`setup-clear-task-preload`: setup commands inherited a task's `LD_PRELOAD`, so on WildAWM's frozen
clock apt refused Debian's Release file and curl refused every real certificate. `SETUP_EXEC_ENV`
clears it for `base.setup()`'s coreutils step and for agy's and Grok's install steps, and the
agent's own run keeps it (Claude Code's no longer does, since 2026-11-13). A task's
`[environment.env]` sits below per-exec env in both layouts, and a task cannot reach the scoped
`AgentConfig.env`.

`agy-mcp-stdio-relay`: agy waits for the optional GET stream before a URL server counts as
connected, and fastapi-mcp's buffering handler sends nothing on it, so trials hung on `MCP: 9
server(s) still connecting`. agy compiles in `disableStandaloneSse` but no setting reaches it.
Harbor now places `agy_mcp_relay.py` in the container and names it as a stdio server for every
`streamable-http` server under agy, on every task. It opens no GET and answers every request. Legacy
`sse` servers stay URL servers, and an image with no `python3` keeps the URL with a warning. A
server's own notifications outside a POST reply do not reach agy.

The relay and the setup clear are held by `test_the_pin_reaches_agy_url_servers_through_the_post_only_relay`
and `test_the_pin_runs_setup_clear_of_a_task_preload` in `packages/ge-core/tests/test_harbor_pin.py`,
so a later replay that loses either fails at the pin move. Grok's MCP connection on this task is
unverified: with an invalid key the run stops at sign-in, so the first run with a real key will
show it.


## 2026-11-16 pin move for every Claude Code safety stop

The pin moved from `efd01db7` to `d81a1977`, the head of `patched/v0.25.0` after harbor-patches#100.
Upstream's base did not move, and `packages/rewardkit` is identical at both commits.

- #100, Claude Code: `safety_stop_event` replaces `refusal_fallback_event`. It also returns two
  other stream-json events for a reply the safety classifier stopped, whatever the CLI did next:
  - `model_refusal_no_fallback`: no other model could go on, and the CLI exits 0 on a synthetic
    reply.
  - An `informational` notice whose content says the model's safeguards stopped a reply: the same
    model went on with the stop noted. Any other informational notice is not a stop.
  `ClaudeCode.run`, `_classify_exec_error`, `refused_in_logs()` and the trajectory's model name
  all read it, so a trial whose stream holds any of the three events records
  `AgentSafetyRefusalError` and scores 0. Harbor's message comes from `safety_stop_error`, which
  names what followed the stop; the fallback message is unchanged. On 2026-11-16, 6 stored trials
  held one of the two new events and no fallback event.
- `test_harbor_pin_refusals.py` runs both pin tests over all three events. On `efd01db7` the
  cases for the two new events fail: a timeout after either one is recorded as
  `AgentTimeoutError` and graded 1, and a run that exits 0 after either one does not raise. The
  fallback cases and the controls pass.

## 2026-11-17 pin move for provider safety stops on every harness

The pin moved from `5f779de2d` to `3aa7ede39`, the head of harbor-patches#101. That branch
carries the two `cursor-auth-file` commits already pinned, so nothing Cursor does changes.
Upstream's base did not move, and `packages/rewardkit` is identical at both commits.

- #101: the safety-stop row of `ERROR_PATTERNS` is held once as `SAFETY_STOP_PATTERN`, and
  OpenAI's "flagged for possible <category> risk" sentence now matches any category, not only
  cybersecurity. Before it, a Codex biology stop on gpt-6.1-sol raised `NonZeroAgentExitCodeError`
  and was graded.
- `BaseInstalledAgent.harness_error_events()` returns the part of an agent's teed output that its
  harness wrote: Codex `turn.failed`/`error` events, and Claude Code `error` and failed `result`
  events. `refusal_in_output()` reads only that part. `refused_in_logs()` is now defined once on the
  base class, so a Codex timeout after a stop scores 0 as a Claude Code one does. Every other agent
  names no filter and keeps False there.
- `test_harbor_pin_refusals.py` adds two Codex cases: a live biology stop raises the refusal, and a
  timeout whose synced `codex.txt` holds it scores 0 without the verifier. Both fail on `5f779de2d`
  with the `NonZeroAgentExitCodeError` trial 43f664db recorded.

## 2026-11-17 pin move for a Cursor lab version

The pin moved from `01f41f181` to `5f779de2d` (`cursor-auth-file`). Upstream's base did
not move. `cursor_cli.install` downloads `downloads.cursor.com/lab/<version>/...` when
a version is set, and still runs `https://cursor.com/install` when it is not.

## 2026-11-16 pin move for a Cursor login file

The pin moved from `d81a1977` to `01f41f181` (`cursor-auth-file` on the fork, not yet the
tip of `patched/v0.25.0`). Upstream's base did not move. The diff is
`cursor_cli.py` and `test_cursor_cli_auth.py`: a trial with `CURSOR_AUTH_JSON_PATH` and
no `CURSOR_API_KEY` seeds `~/.config/cursor/auth.json`; a key still wins when both are
set. `packages/rewardkit` is unchanged at the two commits.

## 2026-11-19 pin move for antigravity-cli reasoning tokens

The pin moved from `3aa7ede39` to `7f93db4f`, the head of `patched/v0.25.0` after
harbor-patches#102 (`Patch: agy-reasoning-tokens`). Between them, `3aa7ede39` (`fix/safety-stop-every-agent`)
has an identical tree to `ddd94ddb`, the merge of harbor-patches#101 onto `patched/v0.25.0`. Upstream's
base did not move, `git diff 3aa7ede39..7f93db4f` touches only
`src/harbor/agents/installed/antigravity_cli.py` and `tests/unit/agents/installed/test_antigravity_cli.py`,
and `packages/rewardkit` is identical at both commits.

- `#102`, `antigravity_cli`: `_stream_usage_totals()` returns a 4-tuple adding optional
  `thinking: int | None` from each usage event's `thinking_tokens` (none when absent, summed when
  any event reports it, merged across repeated steps via max). Because `thinking_tokens` is
  already inside `output_tokens`, `_apply_stream_usage()` does not add it to completion tokens;
  when `thinking is not None`, it merges `"total_reasoning_tokens": thinking` into
  `trajectory.final_metrics.extra` (so `FINAL_TOKEN_EXTRAS["reasoning_tokens"]` / `sealed_total()`
  in GE reads it on sealed single-step and multi-step traces).
- `packages/ge-core/tests/test_harbor_pin_reasoning.py` runs
  `AntigravityCli.populate_context_post_run` on result, repeated-step, mixed and absent-thinking
  streams and checks the sealed reasoning and completion totals, including reasoning `63`, `30`,
  `15` and an absent key. `test_antigravity_cli_sealed_reasoning_total_reads_in_ge_metrics` in
  `services/api/tests/test_metric_registry.py` checks that GE reads `63` from a result stream
  and leaves the reasoning metric absent when no thinking tokens are recorded. The pin tests
  fail on `3aa7ede39` because `_apply_stream_usage()` did not write `"total_reasoning_tokens"`.

## 2026-11-19 pin move for a regrade of a shared step under an allowlist

The pin moved from `7f93db4f` to `64d7feea`, the head of `patched/v0.25.0` after
harbor-patches#104 (`Patch: regrade-shared-network`). Between them is `051dc2fb`, harbor-patches#103
(`grok-context-window`), which landed after the last pin. Upstream's base did not move.
`git diff 7f93db4f..64d7feea` touches only `grok_build.py`, `regrade.py`, `trial.py` and their
tests, and `packages/rewardkit` is identical at both commits.

- `#104`, `trial` and `regrade`: `Trial._init_agent_environment` skipped every network plan on a
  regrade, on the belief that a regrade never starts the agent environment. It does start it, to
  replay a shared-mode verifier. When that verifier's allowlist differed from the baseline (a run's
  judge host in `verifier.extra_allowed_hosts`), Docker had no egress control and refused the policy
  with `network_mode='allowlist' is not supported by EnvironmentType.DOCKER environment`, so every
  regrade of a multi-step trial whose judge timed out failed (GE#2361). A regrade now plans each
  shared step's verifier phase, and no agent phase, through the new `Trial._planned_phases` and
  `_verifier_mode`; a separate step plans nothing there. `RegradeTrial._validate_network_policy_modes`
  stays a no-op, since a replayed shared verifier is validated when it switches the agent
  environment.
- `#103`, `grok_build`: a `context_window` agent option (an integer of 1 or more, never a boolean)
  writes `[model.<slug>].context_window` into Grok's `config.toml`, for the `model_name` slug or
  `grok_config.models.default`; with neither, the agent refuses to start. A `[model.<slug>]` table
  that carries no `base_url`, `env_key` or `api_backend` no longer counts as a custom route, so a
  `context_window` alone keeps native xAI routing (GE#1544).
- `test_the_pin_regrades_a_shared_step_under_an_allowlist` in
  `packages/ge-core/tests/test_harbor_pin_regrade.py` builds a two-step task on an allowlist environment (one
  separate step, one shared), calls `Trial.create` for a regrade of a recorded source trial with
  `extra_allowed_hosts=["judge.example"]`, and asserts the agent environment gets the allowlist
  baseline and exactly one phase, the shared step's verifier phase (`pypi.org` and `judge.example`).
  It fails on `7f93db4f`, where the agent environment gets no network policy, and passes on
  `64d7feea`.
- `test_grok_build_binds_context_window_to_catalog_context_windows` in
  `packages/ge-core/tests/test_launch_options.py` asserts `user_facing_launch_options("grok-build")`
  binds `context_window` to the catalog's `context_windows` (`agent_option`, no default, optional),
  and that `admit_launch_options` admits only the picked model's listed sizes (`256000`/`500000`)
  and refuses `0`, a boolean and an unlisted size. It fails on `7f93db4f`, whose adapter lacks the
  option, and passes on `64d7feea`.
- The Run setup guide (`services/api/src/ge_api/docs_seed/run-setup.json`, "Harness options" under
  Agent) lists every pinned harness's user-facing launch options with their values, read from
  `user_facing_launch_options` at `64d7feea`, and says Grok Build's `context window` is a select of
  the picked model's catalog sizes (such as 256k and 500k) on a native xAI route. A later pin move
  that changes a harness's options updates that table.

## 2026-11-19 pin move for judge requests that share a cached prefix

The pin moved from `64d7feea` to `ac78d9da`, the head of `patched/v0.25.0` after
harbor-patches#105 (`Patch: prompt-cache-writes`, two commits, merged by rebase). Upstream's base
did not move. `git diff 64d7feea..ac78d9da` touches only RewardKit's `judges.py`, `reward.py`,
`runner.py` and their tests.

- GE grades through `ge-rewardkit` (`ge_criteria/verifier.py`), which runs each reward (one judge
  TOML file) alone through `reward.arun`. Everything below applies to one reward's requests, and
  parts that share a judge never share a request on the platform.
- Individual mode: every request for one reward sends the same system prompt (the template plus
  that reward's whole rubric, marked for Claude's cache), then the evidence with a marker on its
  last block, then a closing block naming the one criterion to score. Requests are byte-identical
  through the evidence, so after the first one each reads it from cache once that prefix reaches
  the model's minimum length for prompt caching (a shorter one is sent in full each time). The first
  request of each evidence and score schema runs before the rest, since Anthropic serves an entry
  only once its writer's response has begun. The judge now reads the rubric, the evidence, then the criterion to
  score, where it read only its own criterion before the evidence.
- Batched mode: the judge answers two or more criteria of one reward that share a score format in
  one name-free array, `{"scores": [{"criterion", "score", "reasoning"}]}`.
- An agent judge's reply example has the shape its schema requires.
- RewardKit's own runner (`rewardkit.runner._run_all`, with `shared_llm_call` in `reward.py`) also
  groups parts that share a judge: one batched request, every part's rubric in each individual
  request, the shared usage recorded on the first part, and a guarded judge grouped only when each
  part's guard reads the same files. Guards can read different files only in individual mode,
  because RewardKit refuses per-criterion `files` in batched mode. No GE path calls that runner
  (`ge_criteria` imports only its layout helpers), so none of this grouping reaches a platform
  grade.
- The saving on platform grades is unmeasured, and scores were not replayed on the new layout
  (principal, 2026-11-19), so grade parity with the old pin is unverified.
- `packages/ge-core/tests/test_harbor_pin_judge_cache.py` runs RewardKit's `run` on two parts of
  two criteria on one Claude judge against a fake model:
  - `test_the_pin_grades_parts_that_share_a_judge_in_one_request` expects one batched request
    whose rubric names all four criteria and whose part2 score is 0.5. A part left out of
    that request scores 0.0, so the test fails.
  - `test_the_pin_sends_individual_criteria_one_cached_prefix` expects four individual requests
    whose prefix is byte-identical and names all four criteria.
  - `test_the_pin_groups_guarded_parts_only_when_their_guards_read_the_same_files` runs a guarded
    judge in individual mode. Parts whose guards read the same files share one rubric, and parts
    whose criteria read files of their own keep a rubric each.
  - All of them fail on `64d7feea`, which sends two batched requests and gives each individual
    request a rubric naming only its own criterion, and pass on `ac78d9da`.
- `packages/ge-criteria/tests/test_platform_judge_cache.py` grades the same two parts through
  `ge_criteria.verifier.run`. In batched mode each part sends its own request on both pins. In
  individual mode each part's requests share one prefix through the evidence that names both of the
  part's criteria, and the part's first request ends before the rest start. That case fails on
  `64d7feea`, where each request's rubric names only its own criterion, and passes on `ac78d9da`.
- At this pin, criteria that share one score format get the name-free schema, which does not grow
  with the criteria, so the grammar limit no longer refuses them. Every individual request now ends
  in a user turn, the closing block. `test_harbor_pin_refusals.py` follows:
  - The halving cases alternate Binary and two-point Likert criteria, whose schema still names each
    criterion and so can still be refused.
  - The system-only retry case runs in batched mode, the one mode that can still send the system
    prompt alone.
  - `test_the_pinned_rewardkit_grades_a_large_part_of_one_format_in_one_request` sends 30 Binary
    criteria to the same refusing provider and expects one request. It fails on `64d7feea`, which
    is refused and halves the part, and passes on `ac78d9da`. The other cases pass on both pins.

## 2026-11-21 pin move for the Muse Code and Cursor sign-ins

The pin moved from `ac78d9da` to `326c62a9` on `patched/v0.25.0`, which adds four squash-merged
commits: harbor-patches#106 (`a054db56`), #109 (`bab01ce6`), #107 (`51b98e05`) and #108.
Upstream's base did not move. `git diff ac78d9da..326c62a9` touches `muse_code.py` and
`cursor_cli.py` under `src/harbor/agents/installed/`, their unit tests,
`examples/configs/agents/muse-code-job.yaml`, and, from #109 only, `src/harbor/trial/trial.py`
with two tests. RewardKit and every other harness are unchanged.
`packages/ge-core/pyproject.toml` and `packages/ge-criteria/pyproject.toml` both name the commit.

- **#109.** A multi-step trial's mean reward divides by the task's configured step count, so a
  step with no verifier result (a verifier failure, or a step never run because the chain stopped
  on a fatal failure or `min_reward`) counts as 0 instead of leaving the denominator. A chain that
  passes 2 of 8 steps and stops no longer records 1.0. A regrade shares the function. It rides
  this pin move because it sits under #107 on the fork; it is not part of the Muse change.
  `packages/ge-core/tests/test_harbor_pin_multistep.py` runs the installed Harbor's mean on a
  chain stopped after 2 of 8 steps and on one step without a verifier result, so a later pin that
  loses the change fails there.

- **#106.** With no `META_API_KEY`, muse-code reads `MUSE_AUTH_JSON_PATH`, the host path of a
  `muse login` auth.json. `check_model_credentials` accepts that path in place of a key. `run()`
  uploads the file to `$XDG_CONFIG_HOME/muse/auth.json` in the sandbox and sets `MUSE_AUTH_PATH`
  to it. A key wins: with one set, the file is not uploaded.
- **#107.** muse-code now uploads its file just before the CLI runs. muse-code and cursor-cli
  (whose seeded `~/.config/cursor/auth.json` it also covers) each remove the file in a `finally`
  once the CLI ends, failed runs included. The verifier runs in the same sandbox, so before this a task's
  tests could read the user's sign-in after the agent phase. The CLI still reads the file while
  it runs, so a task's own code can reach it during the agent phase until the credential proxy
  (TM-05, TM-30) lands. Devin's `credentials.toml` is not covered.
- **#108.** cursor-cli's `check_model_credentials` accepts `CURSOR_AUTH_JSON_PATH` in place of
  `CURSOR_API_KEY`. Before it, the job preflight refused a Cursor sign-in with no key, so a Cursor
  sign-in launch was most likely refused at job creation (production runs not checked).
- GE's side is in [oidc-byok-vaulting.md](oidc-byok-vaulting.md): a Meta or Cursor
  `oauth_subscription` credential reaches the run as a file the runner writes owner-only and
  names in `MUSE_AUTH_JSON_PATH` or `CURSOR_AUTH_JSON_PATH` (`AGENT_CREDENTIAL_FILES`).
- `test_pinned_harbor_muse_code_seeds_the_runner_s_sign_in_file_and_removes_it` and
  `test_pinned_harbor_cursor_cli_seeds_the_runner_s_login_file_and_removes_it` in
  `packages/ge-core/tests/test_local_runner.py` run Harbor's job preflight and the pinned adapter's
  `run()` on the env GE's channel produces, with no host key. Each expects the runner's file
  uploaded and exactly one command after the CLI's, the one removing that file. On `a054db56`
  the Muse test fails on the removal and the Cursor test on the preflight; both pass on `326c62a9`.
- No real `muse login` file has run through Meta's CLI, so whether the CLI accepts one this way
  is unverified.

## 2026-11-29 pin move for Muse Code on tasks with MCP servers

The pin moved from `326c62a9` to `766a95a2` (harbor-patches#112); upstream's base did not move.
Besides muse-code, the diff touches only `adapters/algotune/` (#110, #111), which the wheel does
not ship. muse-code now sets `mcp_servers`: its config builder already wrote a task's stdio and
streamable-http MCP servers, but `Trial._validate_agent_capabilities` refused every such trial
before the agent started (a finqa fork run on dev, 2026-11-29). `mcp_http_headers` stays off, as
the builder copies no headers. `test_pinned_harbor_muse_code_accepts_a_task_s_mcp_servers` in
`packages/ge-core/tests/test_harbor_pin.py` fails on `326c62a9` and passes on `766a95a2`.

Review finding shown invalid: #2986's reviews asked GE to refuse a Muse sign-in on MCP tasks. The
cleared check refused every MCP task, sign-in or not. Codex and Cursor already run a task's MCP
servers beside a sign-in file and GE refuses neither; TM-05 accepts that exposure until a model
proxy keeps sign-ins out of the sandbox (TM-30's open item), so Muse adds none.

## 2026-12-01 pin move for RewardKit built-in path refusals

The pin moved from `766a95a2` to `c21d007a` (`harbor-patches#113`, `STA-142`); upstream's base
did not move, and `harbor` outside `packages/rewardkit` is unchanged.
`packages/ge-core/pyproject.toml` (both `harbor[dspy]` and `harbor-rewardkit`),
`packages/ge-criteria/pyproject.toml`, and `uv.lock` all name `c21d007a`.

- **#113 (`rewardkit.criteria._evidence`).** Built-in file-reading criteria (`file_exists`,
  `file_contains`, `file_contains_regex`, `file_matches`, `files_equal`, `diff_ratio`,
  `csv_cell_equals`, `json_key_equals`, `json_path_equals`, `sqlite_query_equals`,
  `xlsx_cell_equals`, `image_size_equals`, and `image_similarity` `path1`) enforce the four
  `ge_criteria._evidence` artifact refusals (no symlinks, resolved path inside `workspace`, no
  `tests/reference` segment anywhere in the resolved path, regular file via `lstat`, catching
  `(OSError, RuntimeError)` so Python 3.12 parent symlink loops refuse cleanly), returning
  `False` or `0.0` on refusal. `file_exists` now returns `False` for directories under regular-file
  enforcement; `file_not_exists` uses `lstat()` (catching `FileNotFoundError` and
  `NotADirectoryError` so dangling symlinks count as existing while missing or non-directory
  parent paths pass); `image_similarity` `path2` keeps `resolve_reference` so rubric reference
  paths remain readable.
- `test_pinned_rewardkit_builtins_refuse_symlinks_and_escapes` in
  `packages/ge-core/tests/test_harbor_pin.py` fails on `766a95a2` and passes on `c21d007a`.
