# FM-Bench native seam and missing Harbor environment contract

Status: boundary helper implemented; no Harbor BaseAgent, image installer or
validated benchmark pairing. `fm_bench.play_task` runs the actual upstream
`LLMAgent.play` on a supplied game with its native recorder. The upstream pin is
`271323ba6b70f9295b4cbd30923c80b0202c71ce`.

The missing prerequisite is a task-owned native `Game` and replay cursor. GE's
current generic Harbor instruction/container surface does not identify the
FM-Bench game instance, seed, years, club, parameter overrides, notebook or
committed action log. Constructing a new game from arbitrary defaults would
evaluate a different task. No registered custom-agent import path is provided.

## Required task-provider contract

Implement the following in an approved benchmark image before a Harbor adapter:

- Bake pinned upstream source and a resolved dependency lock into an isolated
  interpreter; FM-Bench is checkout-based, and `pip install .` is unsupported.
- Bake a fixed `ge_fm_task.open_task()` module in that image, with its source hash
  bound to validation evidence. It returns the task's native `Game`, native
  `RunRecorder`, and current packet (`None` only for an unstarted game). The
  adapter must not accept an import path supplied by a launch client or task
  instruction. The image builder, not the instruction, selects this provider.
- Have the provider create/reopen `RunRecorder` with manifest config containing
  `model`, `seed`, `years`, `club`, `param_overrides`, `spend_cap_usd`, `ablations`,
  `max_tokens`, `soft_turn_limit`, `hard_turn_limit`, `memory_mode`, and explicit
  `cap_mode`. Confirm parameters and persisted state belong to this task before
  returning; the helper additionally rejects missing settings, seed mismatch,
  and disagreement between started state and cursor. Use native `rebuild_game`
  for replay; do not synthesize a packet. League seats/shared spend pools need
  a separate interface and are outside this solo-game seam.
- Give each trial a distinct writable native `results/runs/<run_id>` rooted in
  its artifact mount. The recorder's `RUNS_DIR` is a module global; set it once
  inside the isolated per-trial process before constructing the recorder.
- Inject only the selected model route's credentials into that process and pass
  the key/base URL explicitly to `play_task`; do not invoke native config-file
  credential discovery. Bind the route and frozen manifest to trial evidence.
- Harbor owns cancellation/process teardown and native artifact collection.
  Preserve manifest, actions, stops, transcript and result, including suspension
  or failure. Let the task verifier consume this same game/state; never create
  a second game for verification. Add ATIF conversion separately, retaining
  native artifacts and validating the result with Harbor's trajectory schema.

## Evidence and fixtures

The optional test `test_actual_native_spend_cap_preserves_committed_action`
uses actual upstream `Game`, `LLMAgent` and `RunRecorder`, with only the model
provider mocked. It creates an explicitly labeled unit-fixture game (seed 42,
one year, mid club), commits a notebook note, exceeds its spend cap and checks
that native replay artifacts retain the committed action and terminal result.
Set `GE_FM_BENCH_TEST_SOURCE` and optionally `GE_FM_BENCH_TEST_PYTHON` to run it.
It passed on 2026-09-08. Boundary tests also cover missing frozen settings,
mismatched seed, missing resume packet and forwarding prior native spend.

Before availability, add an environment-provider fixture that opens a persisted
task, resumes after a committed action, and proves notebook/state hashes and
recorder configuration match the task verifier. Exercise both settle and
suspend modes, timeout/cancellation, and native result/usage conversion. Then
run a real Harbor trial with a pinned image and explicit model route. No live
Harbor/FM-Bench trial has been run.
