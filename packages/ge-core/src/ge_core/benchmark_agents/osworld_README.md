# OSWorld native seam and missing Harbor desktop contract

Status: prediction/action boundary helper implemented; no Harbor BaseAgent,
runtime installer or validated benchmark pairing. Upstream revision:
`bf0ee4338c32cbbf817fd8473d0a5a9a601a0f6d`.

`osworld.predict_and_step` passes an observation to native `PromptAgent.predict`
and executes its complete action batch through the supplied desktop's native
`step(action, sleep_after_execution)`. It records every returned outcome and
stops the batch when the desktop reports `done`. Native `WAIT`, `DONE` and
`FAIL` are passed through without reinterpretation. Empty actions request the
native user-simulation branch, not successful completion. The helper does not
reset, create, record, grade or destroy desktops.

The missing prerequisites are a prepared task-owned `DesktopEnv`, its matching
observation, and licensed/access-approved task assets. Acquisition metadata
records that gated OSWorld-V2 classes/assets are absent from the local mirror.
Creating a fresh VM or generic browser would not establish this benchmark's
state. No registered custom-agent import path is provided.

A native initialization probe on 2026-09-08 also found a source defect in this
pin: `PromptAgent(model="gpt-4o", action_space="computer_13",
observation_type="screenshot")` raises `KeyError: '\n        "action_type"'`
at `mm_agents/agent.py:286`. The `.format(CLIENT_PASSWORD=...)` call interprets
unescaped JSON braces in its system prompt. The optional native probe records
this exact failure and then verifies the upstream `pyautogui`/`screenshot`
variant, which initializes and runs successfully. Do not enable `computer_13`
or silently patch its prompt; resolve and pin the upstream change explicitly.

## Required task-provider contract

- Package pinned source plus a resolved dependency lock and fixed
  `ge_osworld_task.open_task()` provider in the approved image. Bind the
  provider source hash, VM image, task configuration and assets to evidence.
  The provider import path is fixed by the image builder, not user input.
- Have the environment provision/reset the correct task once, wait its native
  startup/setup delay, start native recording, and return `(agent, desktop,
  observation, settings)`. The agent is the native `PromptAgent` initialized
  with the approved model/platform/action-space/observation settings and reset
  once. Observation must be the native `_get_obs()` from that desktop,
  including screenshot bytes and accessibility tree when configured.
- Settings pin native `max_steps` and `sleep_after_execution`. Count predictions
  as steps; execute all actions in each batch until desktop termination.
  Let `DesktopEnv.step` own sentinel semantics and delays. Feed each returned
  observation into the next prediction without changing screenshot encoding,
  coordinates or accessibility content.
- For `needs_user_response`, invoke the task's native user simulator or exact
  upstream `DEFAULT_USER_RESPONSE`, persist the question/answer event, set
  `observation['user_response']`, and count that prediction. This environment
  branch is required to preserve current OSWorld-V2 behavior.
- Record timestamps, actions, raw model response, screenshots, native info,
  rewards and terminal flags to the trial artifact mount. The helper callback
  runs immediately after each action so earlier outcomes survive a later RPC
  error. Screenshot storage, movie recording, checkpoint evaluation and final
  grading remain native environment responsibilities.
- Run the agent with scoped route credentials in an isolated process. Harbor
  owns cancellation and process cleanup; the environment owns VM cleanup and
  grading. Add native-to-ATIF conversion without inventing missing usage/tool
  observations, and retain all native artifacts. No helper-level ATIF claim.

## Evidence and fixtures

Boundary tests cover multi-action predictions, exact post-action delay, WAIT,
DONE, FAIL, empty-action user-simulation requests, and a disconnected desktop
after an already-recorded action. An optional probe uses actual native
`PromptAgent` reset/predict/prompt/history/parsing with mocked model and desktop
transports; enable `GE_OSWORLD_TEST_SOURCE` and `GE_OSWORLD_TEST_PYTHON` in an
isolated interpreter containing the upstream imports. This remains a unit
fixture and does not validate a live desktop or benchmark task.

The native `pyautogui`/`screenshot` probe passed on 2026-09-08 with model and
desktop transports mocked: native reset, prompt/history handling, two parsed
code actions from one response, then WAIT and DONE, all passed through the
helper with exact timing. Its isolated Python 3.13 runtime needed python-dotenv,
backoff, dashscope, google-generativeai, openai, requests, tiktoken, Pillow and
groq for upstream imports. This import probe used resolved current packages;
it does not constitute a frozen install recipe or validated runtime image.

Required environment fixture: supply an approved task snapshot, run screenshot
and accessibility variants through the real desktop controller, verify click
coordinates and multi-action ordering, then exercise WAIT/DONE/FAIL, user
simulation, max-step exhaustion, startup delay and cancellation. Compare
recorded state/score with the native OSWorld runner for the identical task.
After task assets and image packaging are available, run a real Harbor trial
with explicit image/model-route evidence before roster admission.
