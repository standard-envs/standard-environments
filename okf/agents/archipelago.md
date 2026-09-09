---
type: research
title: "Archipelago agents"
description: "Source evidence, compatibility requirements and integration status for Archipelago agents."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/archipelago_recovery.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/archipelago_delivery.py"
  - resource: "okf/agents/implementation-status.md"
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_agent/main.py"
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_truncated_tools_agent/main.py"
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/main.py"
generated:
  by: "process:benchmark-native-harness-survey"
  at: "2026-09-09T19:02:45Z"
stale_after: "2026-12-09T19:02:45Z"
related:
  - "okf/agents/README.md"
  - "okf/agents/integration.md"
depends_on: []
implements: []
supersedes: []
---

# Archipelago agents

The local source checkout is pinned at `5782671c5bfefb154fd13210b21705feb29e38f0`; a Git status check reported no local changes. The five implementations are separate catalog identities because their stopping rules and context behavior differ. The upstream registry imports Loop, Truncated Tools Loop, ReAct Toolbelt and Singleshot. Responses exists in source but requires an explicit GE binding.

Loop stops when the model returns no tool calls. Truncated Tools Loop changes the tool results presented to subsequent turns. ReAct Toolbelt uses dynamic discovery and an explicit `final_answer` tool, requires todos to be completed or cancelled, and summarizes context through ReSum. Singleshot and Responses each issue a single provider request; Responses may use provider-hosted tools but does not implement a local multi-turn MCP loop.

Integration wave 1 must preserve the pinned runner models, configured prompts, MCP names, timeouts, budgets, toolbelt state and upstream trajectory. Keep the Python 3.13 runner isolated from the Harbor worker. Catalog status is `adapting` until packaged runtime and representative trial evidence exist.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `archipelago-loop` | Archipelago Loop | adapting |
| `archipelago-loop-truncated-tools` | Archipelago Truncated Tools Loop | adapting |
| `archipelago-react-toolbelt` | Archipelago ReAct Toolbelt | adapting |
| `archipelago-singleshot` | Archipelago Singleshot | adapting |
| `archipelago-responses` | Archipelago Responses | adapting |

## Sampled trials and explicit recovery mode

Sampled Harbor runs now cover Loop and Truncated Tools on both Handbook and
APEX-Accounting. Their results and limitations are maintained in
the [implementation checkpoint](implementation-status.md); a completed trial
is not necessarily a benchmark pass or broad API launch approval.

The low-cost DeepSeek V3.2 APEX trial with Truncated Tools completed and reached
the separate grader, but its raw **1.0** was rejected by artifact audit. The
graded answer file was empty; the workbook had only a filter-range change and
no changed cell values, while the judge quoted an answer the evidence did not
contain. That historical result remains rejected. A later free Ling trial using
the opt-in delivery policy and corrected diagnostic task copy delivered 5,572
bytes, reached the separate grader and received a grounded 0.0 for answer errors.
That establishes a sampled integration path, not a benchmark pass or API admission.
The standard Loop run hit the provider's context ceiling; Truncated Tools kept
later prompts around 26–33k tokens without changing the native source or rubric.

Loop and Truncated Tools expose an optional GE compatibility policy,
`tool_call_recovery=true`, for Chat Completions. It withholds an entire response
containing malformed tool arguments and asks the model to regenerate, at most
twice. It never repairs a proposed command or executes a rejected sibling call.
The default remains upstream-faithful. Recovery-enabled results are explicitly
labelled in native JSON, ATIF extras and Harbor agent metadata, with rejected
response usage retained. Native token/cost budgets and non-default accounting
modes are incompatible with this policy; use gateway and outer runtime limits.
See the [runtime contract](../../packages/ge-core/src/ge_core/benchmark_agents/README.md)
for exact behavior and constraints. No catalog identity is promoted by this option.

The separate `final_answer_path` option maps a native console answer to a
converted task's explicit container file path. It is disabled by default and
records `native-final-answer-file-v1` provenance, source and content hash. An
existing nonempty answer is preserved; delivery errors retain native usage and
fail the Harbor run. It does not change the native loop or invent a tool action.
The APEX diagnostic verifier copy requires nonempty prose regardless of incidental
workbook changes; the shared dataset and historical artifacts remain unchanged.

The [local preparation workflow](../../scripts/agents/README.md) now reproduces
that explicit APEX contract in a fresh bundle with pinned images and source,
task, patch and agent-configuration hashes. Its rebuilt image passed native
stdio discovery for all six MCP servers and exposed all 15 tools through the
loopback HTTP proxy. This is transport/packaging evidence, not model or grading
proof; the workflow rejects task shapes outside the sampled prose contract.

The prepared v2 pairing also completed actual Harbor controls: no-op returned
zero without a judge call, while the collected reference answer returned one.
A fresh free Ling run delivered 6,717 verified bytes and reached grading with
no exception, receiving zero. The answer deferred the required adjusting entry;
the judge's separate count of already-posted entries is a literal rubric
interpretation, not a claim that two new entries were proposed. The
[retained receipt](../../docs/spike/benchmark-native-free-20260908/prebuilt-followup.json)
distinguishes this integration result from benchmark capability and general
judge qualification. All admission blocks remain in place.

The approved GUI milestone now has a tested
[launch-profile contract](integration.md#trusted-launch-profiles). It binds each
Archipelago variant to its own task, images, model operation and explicit kwargs;
fixture evidence is not a live launch approval. Worker enforcement and task-aware
API admission are connected; GUI integration remains open in the
[implementation checkpoint](implementation-status.md).
The wrapper now also captures its source fingerprint and declared API operation
before execution. New gateway proof requires those recorded facts; historical
trial artifacts remain unchanged and do not automatically acquire new proof.
The shared task-image inspector now reads both exact images from the prepared
APEX v2 task, without executing code or changing its files. Frozen-profile helpers
are tested through an isolated API submission, but the real APEX pairing has not
been qualified or enabled in the GUI. No test profile is a deployed admission seed.

## Reviewed source entrypoints

- [loop_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_agent/main.py)
- [loop_truncated_tools_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_truncated_tools_agent/main.py)
- [react_toolbelt_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/main.py)
- [react_toolbelt_agent/tools.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/tools.py)
- [react_toolbelt_agent/resum.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/resum.py)
- [singleshot_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/singleshot_agent/main.py)
- [responses_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/responses_agent/main.py)
- [responses_agent/conversion.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/responses_agent/conversion.py)
