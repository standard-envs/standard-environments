# ALE Claw native seam and missing Harbor desktop contract

Status: native deployer boundary helper implemented; no Harbor BaseAgent,
runtime installer or validated benchmark pairing. Upstream revision:
`75a3f866535946b67f9a57e4f158eb30ad50be8a`.

`ale_claw.run_task` delegates to the native `AleClawDeployer(executor)`:
`install()`, `launch(instruction)`, then `parse_artifacts(...)`, including failed
and timeout results. It returns the native result unchanged. The caller must
map its status; step-budget exhaustion is native `completed`, which does not
imply a passing benchmark score. Cancellation propagates to the caller.

The missing prerequisite is a live task-owned CUA desktop and endpoint
lifecycle. A generic Harbor shell environment does not supply that desktop.
The helper deliberately neither provisions a VM nor substitutes shell actions
for computer tools. No registered custom-agent import path is provided.

## Required task-provider contract

- Bake the immutable ALE source and frozen Python 3.12/3.13 dependency lock
  into the approved task image, including the per-agent `ale-ale-claw`
  dependencies. Upstream pins cua-agent 0.7.38, cua-computer 0.5.17 and cua-core
  0.1.18; installing only root dependencies does not install the agent.
- Bake a fixed `ge_ale_task.open_task()` provider in the approved image; bind
  its source hash to validation evidence. It returns a prepared executor and
  a native `TrajectoryBuilder` seeded with the task instruction. Its executor
  exposes `config` (`AleClawConfig`), absolute writable `work_dir`,
  `type` (`local` or `docker`), `sandbox.endpoint`, `sandbox.os`, and
  `cua_bridge_url()`. The last URL points to the same task desktop. The image
  builder fixes this provider; clients cannot submit import paths.
- The environment owns CUA server health, desktop reset/task setup, screenshot
  resolution, authentication, network routing, grading and teardown. Perform
  these before/after the agent process, not inside `run_task`.
- Preserve native default MCP substrate and GUI transport. Bake Node and the
  pinned VM/CUA MCP assets into the image, and verify native bootstrap helpers
  reuse them without package acquisition during the trial. Switching to the
  legacy session transport solely to avoid installation is not parity.
- Start a separate scoped-credential process per trial. Configure explicit
  `AleClawConfig.api_key`/`base_url` for the selected route, retaining approved
  native agent options and defaults. Harbor enforces the outer timeout and
  process-group cancellation; collect partial work files on cancellation even
  when `launch()` has not returned a native result for `parse_artifacts`.
- Preserve transcripts, sessions, memory, screenshots, native result, and
  builder serialization. The native schema is **ALE-v1.0**, described upstream
  as ATIF-inspired. Tool calls use `id`/`name`; this is not automatically Harbor
  ATIF. Implement an explicit converter and validate it with Harbor's schema
  before setting `SUPPORTS_ATIF`.

## Evidence and fixtures

Boundary tests verify exact deployer/parse order, unchanged completed/failed/
timeout results, endpoint rejection and propagated cancellation. They mock the
deployer and establish only the call boundary; no actual ALE native loop or
desktop trial has been executed.

Required native fixture: instantiate the actual deployer against a prepared CUA
desktop with deterministic model transport replies producing a screenshot,
computer action, file mutation and done signal. Confirm native transcript,
memory/session files and parsed ALE trajectory refer to the same task desktop.
Repeat with compaction/memory flush, a tool failure, step exhaustion and
cancellation; validate the ATIF conversion against recorded screenshots/tool
outcomes. Only a subsequent real Harbor trial on a pinned task image and model
route establishes compatibility.
