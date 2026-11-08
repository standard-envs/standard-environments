# Direct benchmark agent ports

These modules port benchmark-authored agent strategies into Harbor. Harbor
continues to own the environment, tool execution, cancellation, grading and
results. A port does not install or invoke the benchmark's runner.

## EnterpriseBench policy

`enterprisebench_policy.py` ports the two-phase ReAct prompt, parser, replay
and ordinary native-client argument coercion from EnterpriseBench revision
`6b3c501763645cbe1d7f314c6481643f6cd0c52e`, specifically
`Evaluate/graph.py` and `Evaluate/client.py`. It derives from that MIT source;
the redistributed notice is `LICENSE-MIT-ENTERPRISEBENCH`.

The public source `get_base_prompt` is called with a list of tool objects by
the batch client even though it interpolates its argument as text. This port
corrects that boundary by rendering each Harbor OpenAI function definition
with the source separators, parameters and generated required-field example
before interpolation. It does not require the source's nonexistent examples
file. Think and action remain separate phase prompts, with the source action
stop strings and the last five trajectory entries used for the source emoji
summary. With source subtasks absent, think status remains `Analyzing task...`.

Action parsing preserves the source fallback order but bounds input at 65,536
characters and decoded values at depth 64 and 8,192 nodes. Python dictionaries
are accepted only after bounded literal-AST inspection; results must be finite,
JSON-compatible dictionaries with string keys. Ordinary parse failures retain
the source failed-action object, while resource ceilings fail explicitly.

Tool arguments receive top-level Pydantic coercion followed by Draft 2020-12
JSON Schema validation. Union and null types, enums, nested constraints,
required fields, defaults and `additionalProperties` are enforced. Generated
internal field names and aliases preserve schema names that collide with
Pydantic or `create_model` controls. Omitted optional fields stay omitted unless
the schema declares a default, and integer values accepted by `number` schemas
are not rounded through a float conversion. Schema and argument failures use
fixed, input-free messages.

Replay retains the first system message and instruction plus the largest recent
suffix that fits the model context estimate. Messages remain whole during
compaction. JSON thoughts become source `Thought:` text; actions, rejected
arguments and tool observations use plain assistant/user content rather than
fabricated provider tool-call IDs or native tool roles.

This module declares no model connection and performs no model request, task
tool call, lifecycle work, grading or persistence. The local characterization
fixtures do not establish native EnterpriseBench service/grader compatibility
or qualify a launchable agent registry entry.

`enterprisebench.py` composes that policy as `enterprisebench-react`, preserving
separate think and action model requests and the source's 0.1 temperature, 8,192
token default, five-attempt linear 15-second backoff and a line-prefixed,
action-only observation stop string. It retries timeout, connection, rate-limit
and server failures; permanent request errors fail immediately. A run on a
self-hosted model with sampling set passes `sampling_temperature` and
`sampling_top_p`, which replace the source temperature and any configured value. Usage counts one
logical phase, so recovered physical retries are not separately represented.

The direct agent requires one nonempty stdio MCP catalog, rejects action-name
collisions with `Final Answer` and `clarify`, and uses a single task-scoped Harbor
client for serial calls. Replayed JSON is capped at 65,536 characters with an
explicit omission marker. Retained native results, responses, request evidence,
the rendered catalog and the aggregate transcript have separate artifact bounds.
MCP `isError` and per-call transport failures become observations so the policy
can recover. Catalog and startup failures remain fatal. No provider-native tool
calls, synthetic call IDs or tool-message linkage is invented.

Only actual tool observations advance the ten-step default. A separate 50-cycle
default bounds think/action repair decisions, including malformed, unknown and
invalid calls. Unlike the source final node, step or cycle exhaustion cannot turn
an empty answer into success. The policy may produce a final answer after the
last allowed tool call. Final answers accept either supported action envelope,
must carry nonblank string input and are recorded as a normalized terminal
assistant message. Clarification is unsupported; setting
`enable_clarification=true` or emitting `clarify` fails explicitly.

The run, MCP lifecycle and cancelled child cleanup share one scoped task execution
mask, while model credentials remain available only to host inference. The source
system prompt can be prefixed but not replaced. Every exit writes scrubbed native
request/response evidence plus validated ATIF through the shared artifact path.
There is no EnterpriseBench platform import, native service wrapper, checkpoint
database, provider discovery, shell fallback or benchmark-runner ownership. Local
fixtures prove this policy and lifecycle boundary only; native EnterpriseBench
service/grader compatibility and registry admission remain later gates.

## Archipelago ReAct Toolbelt state

`toolbelt_state.py` ports the dynamic toolbelt, todo and final-answer policy
from Archipelago revision `5782671c5bfefb154fd13210b21705feb29e38f0`,
specifically `runner/agents/react_toolbelt_agent/tools.py`. It derives from
that Apache-2.0 source; the redistributed license is
`vendor/ARCHIPELAGO-LICENSE`. Standard Environments modified the policy to make
it a pure Harbor-side helper with local dictionary types and bounded input
validation.

The state begins with no selected domain tools. It advertises the five pinned
meta-tool schemas in their source order, selected domain tools sorted by name,
and the pinned `final_answer` schema. Catalog names must be unique and cannot
collide with a meta-tool or `final_answer`; returned schemas and todo snapshots
are copies. Inspection resolves local `$defs` and `$ref` values without
changing the catalog, using object schemas for cycles and unresolved references
and preserving boolean-schema meaning.

Toolbelt additions enforce a positive integer capacity. The reusable helper
defaults to 80 and honors a smaller explicit bound; the later public ReAct
agent fixes its toolbelt capacity at that default rather than exposing an agent
configuration override. Malformed meta-tool input and ordinary state conflicts
remain JSON observations. Todo writes preserve the source's partial-update,
merge, conversion, ordering and summary behavior, with an explicit boolean
guard for `merge`.

Final-answer parsing requires an object containing a nonblank string answer and
one of the exact statuses `completed`, `blocked` or `failed`. Invalid input
raises a bounded `ValueError` for the future orchestrator to convert into an
observation. This deliberately replaces the source's malformed-JSON-as-answer
fallback and its implicit completed status.

This module declares no model or task environment and performs no inference,
tool execution, lifecycle management, cancellation, grading or artifact
persistence. Those remain Harbor responsibilities and will be composed by the
public agent port; no Archipelago installation or `runner.*` import is used.

## Archipelago ReAct Toolbelt context

`toolbelt_context.py` ports the ReSum and tool-result head-tail policies from
Archipelago revision `5782671c5bfefb154fd13210b21705feb29e38f0`, specifically
`runner/agents/react_toolbelt_agent/resum.py` and `tool_result.py`. It derives
from that Apache-2.0 source under `vendor/ARCHIPELAGO-LICENSE` and retains its
summary prompt, context thresholds, formatting strings and result boundaries.

The helper uses pinned LiteLLM metadata and local token estimation. Summary
generation is an injected async callback supplied by the later direct Harbor
agent; this module makes no model or network request. A successful summary
replaces older active context with one formatted user message containing the
running summary and recent activity. System messages remain separate, and
multimodal content is not flattened into fabricated text.

Summary state changes transactionally only after a nonblank callback result.
The later orchestrator owns a separate append-only raw history, so this helper
does not mutate pre-request history or infer history boundaries from a summary
marker in user content. Summary requests are recorded separately by that agent
for audit. Failed or cancelled summaries therefore preserve both active input
and the last successful summary without duplicating or deleting trajectory data.

Tool-result limiting returns a deep copy and applies the source policy to each
string or text block independently. Images and other fields are unchanged. This
is distinct from the Loop Truncated Tools line/character policy. The helper
declares and performs no environment action; task services, execution scopes,
trials, cancellation, grading and persistence remain Harbor responsibilities.

## Archipelago ReAct Toolbelt

`archipelago_toolbelt.py` composes the reviewed state and context policies into
a direct Harbor agent. It ports `react_toolbelt_agent/main.py` from Archipelago
revision `5782671c5bfefb154fd13210b21705feb29e38f0` under the same Apache-2.0
license. Its import path is
`ge_core.benchmark_agents.archipelago_toolbelt:ArchipelagoReActToolbeltAgent`
and its identity is `archipelago-react-toolbelt`. This unregistered policy
slice does not change the older source-runner entry in Harbor's agent catalog.

The agent requires task MCP definitions and keeps one `HarborTaskTools` client
for discovery, serial calls and cleanup. It starts with no domain tools in its
fixed 80-tool belt. Meta calls execute during the source-order scan, while
domain calls queue until the scan is complete and check current membership only
when they execute. Thus a later add enables an earlier queued call and a later
remove disables one. The port does not advertise or synthesize a shell tool.

Every response call envelope is validated before meta or domain effects. Calls
must be a list of objects with function objects and unique nonempty supplied
IDs. Invalid envelopes fail with the raw response retained; IDs are never
invented. Once the envelope is valid, non-string names or argument payloads,
unknown or inactive tools, invalid JSON and non-object arguments become bounded
tool observations. Task MCP transport failures remain fatal without exposing
their raw error through model history. Ordinary MCP `isError` results remain
results. Multimodal formatting uses the shared formatter, applies the Toolbelt
head-tail limit to immediate text results, and places deferred images after all
serial result messages, including partial images preserved before a later
fatal sibling.

`final_answer` always stops the response scan. Queued domain calls and later
siblings receive explicit skipped observations and never execute. Pending or
in-progress todos reject completion with the pinned source message; invalid
arguments become a bounded observation. A valid `completed` status returns,
while `blocked` and `failed` retain their answer/status evidence and raise a
Harbor-visible failure instead of being mislabeled completed.

ReSum uses the same scoped model route and safe completion options as ordinary
turns, with no tools, the configured `llm_response_timeout` (default 600 seconds) and
the pinned summary system message. Proactive summary failure is recoverable except cancellation;
reactive failure after a context-window exception propagates. Every actual
summary and main request is included in shared usage accounting. Successful
summaries replace only active model context. The artifact history remains
append-only and records clearly labeled copies of summary prompts, outputs and
bounded failures separately from the unmodified main history. Only reductions
in active message count increment `compaction_count`.

Plain assistant text never terminates this strategy. It receives the pinned
no-tools reminder; an empty choices list receives the explicit final-answer
continuation. Model timeouts consume a step, and context-window recovery also
consumes its turn. The supported configuration is exactly `max_steps` (default
`250`), `timeout` (`10800`), `llm_response_timeout` (`600`) and
`tool_call_timeout` (`60`) with the shared validation rules. Toolbelt and ReSum
limits are fixed and resume or other constructor/configuration options are
rejected.

The complete timed MCP lifetime is inside `task_exec_scope`, so model fields
are masked during startup, listing, calls and child cleanup without changing
host model inputs or artifact scrubbing inputs. Completion, exhaustion, outer
timeout, cancellation, model/client failure and truthful non-completed finals
all preserve available sanitized transcript, validated ATIF and known usage.
When a matching binding exists, immutable source facts are captured before MCP
construction and remain pending through cleanup and completed persistence.
Final verification alone marks them final; refusal rewrites completed artifacts
as failed, while model, transport, cancellation and writer errors stay primary.
The port installs no dependency, imports no `runner.*` module, invokes no
benchmark runner and performs no grading, task-source edit or answer upload.

## Archipelago Loop

`archipelago_loop.py` ports the default Loop strategy from
`https://github.com/Mercor-Intelligence/archipelago` source revision
`5782671c5bfefb154fd13210b21705feb29e38f0`, specifically
`runner/agents/loop_agent/main.py`,
`runner/agents/loop_truncated_tools_agent/main.py`, and the formatter behavior
from `runner/utils/mcp.py`. The request/usage behavior extracted into `model.py`
also follows the relevant parts of `runner/utils/llm.py` and
`runner/utils/usage.py`. Both modules derive from the pinned source revision
under Apache-2.0; the redistributed license is `vendor/ARCHIPELAGO-LICENSE`.
Both are modified by Standard Environments for the Harbor boundary.

The Harbor import path is
`ge_core.benchmark_agents.archipelago_loop:ArchipelagoLoopAgent`; its identity
is `archipelago-loop`. The Truncated Tools import path is
`ge_core.benchmark_agents.archipelago_truncated:ArchipelagoTruncatedToolsAgent`;
its identity is `archipelago-loop-truncated-tools`. These ports remain
unqualified and are not live registry entries; this slice does not change
registration or admission.

### Supported behavior

- The initial conversation is an optional `system_prompt` followed by the
  Harbor instruction.
- Model responses and tool observations remain ordered. Multiple tool calls in
  one response execute serially.
- An empty choices list appends a user `continue` turn. A LiteLLM model timeout
  consumes its current step and the loop continues.
- A response without tool calls terminates the loop only when it contains a
  nonblank final answer.
- Provider-reported input, output, cache and cost counters reach `AgentContext`
  only when they are known for every model call. Missing counters remain
  unknown and the transcript marks token usage incomplete.
- `transcript.json` retains the recorded `messages`, `status` and `usage`, while
  `trajectory.json` is a validated ATIF-v1.7 view with original tool-call links,
  multimodal content and known aggregate usage. Both persisted copies are
  sanitized against scoped credential values; the live conversation is not
  rewritten.

Supported `agent_config_values` are exactly:

- `max_steps` (default `100`), a positive integer
- `timeout` (default `10800`), a positive finite number of seconds
- `llm_response_timeout` (default `600`), a positive finite number of seconds
- `tool_call_timeout` (default `60`), a positive finite number of seconds

Truncated Tools accepts those four values plus `max_output_lines` (default
`200`) and `max_output_chars` (default `32768`). Both truncation limits must be
positive integers. The base Loop continues to reject both variant-only fields.

Supported `orchestrator_extra_args` are exactly `max_tokens` (positive integer),
`temperature` (finite from 0 through 2), `top_p` (finite, greater than 0 through
1), `seed` (integer), and `stop` (a nonempty string or one through four
nonempty strings). Unknown fields, including model routing, credentials,
messages, tools, streaming, timeouts and retries, are rejected before inference.

Unknown configuration, legacy wrapper options and unknown constructor kwargs
are rejected. Trajectory resume, legacy recovery settings and other unsupported
modes are rejected explicitly.

### Harbor tool adaptation and explicit differences

Without task MCP configuration, the only advertised tool is
`exec_command(command: str, cwd: str | None = None)`. It calls the supplied
`BaseEnvironment.exec` with the configured tool timeout. Stdout, stderr and the
return code become the same JSON observation as before, including nonzero exits.

With configured task MCP servers, one `HarborTaskTools` client lives inside the
run timeout. Its catalog is listed once and advertised unchanged; the shell tool
is not added. Discovery failure or an empty catalog stops before a model call.
Calls from one response execute serially with their original IDs. Malformed
arguments and unknown advertised names become bounded observations without a
client call. An ordinary MCP `isError` result remains an observation. A
`TaskToolError` is instead fatal: remaining sibling calls are not attempted,
the bounded client cleanup runs, and the failure propagates without retry or
replay. This deliberately differs from upstream's recoverable tool timeout.

MCP result formatting keeps one immediate tool message per call. Text blocks
remain individual parts, and empty text becomes one space. Anthropic routes
embed data-URI images in the tool result; other routes receive image-only
placeholders and separate user image messages after sibling tool results. This
port does not carry upstream image resizing, compression, or capability guesses.
Malformed result content stays associated with its call as a bounded
observation. Empty MCP content becomes a linked single-space text placeholder.

Truncated Tools applies the pinned upstream line-first algorithm independently
to each MCP tool-message text block and to text blocks in deferred image
messages. Shell `stdout` and `stderr` are each capped before they are combined
as JSON, so their combined observation can exceed one `max_output_chars`
allowance. Assistant text and image data are unchanged. No Archipelago installation, `runner.*`
import, gateway, subprocess bridge, or other environment framework is used.

The upstream request helper applies a five-retry policy around selected model
errors. This first direct slice does not import that runner utility and does not
claim retry parity: LiteLLM SDK retries are set to zero, model `Timeout` consumes
one loop step, and other transport failures propagate. The Harbor outer timeout
and cancellation both persist available partial state and then propagate.

Unlike the pinned upstream default, a blank no-tool response is rejected rather
than accepted with a `No content` logging placeholder. This retains the existing
Harbor wrapper's nonempty-final-answer guard. Loop and Truncated Tools declare
ATIF support because completion, timeout, failure, step exhaustion and
cancellation all persist validated trajectories with honest status.

Artifact fixtures qualify conversion and persistence only. They do not qualify
either port for registry admission, live execution or GUI behavior.

For Loop, Truncated Tools, Singleshot and Responses, a matching direct binding's
source identity is captured at guarded run entry before model or task action.
It is rechecked only after cleanup, optional answer delivery and completed
artifact persistence; source rejection rewrites those artifacts as failed.
`finalized` therefore attests to the captured endpoints, not continuous runtime
observation. A source change restored between them is outside this interval,
and capture does not qualify registry admission, provider compatibility or a
live benchmark result.

Model credentials and endpoints are resolved per call through Harbor's model
connection helpers using only the agent's scoped `extra_env`. Missing scoped
credentials and unsupported routes fail before LiteLLM is invoked. Ambient
process credentials are never used or mutated. Each direct agent's inspectable
`MODEL_CONNECTION` and the scoped request resolver share one declaration; this
does not prove a provider, registry admission, or GUI availability.

Harbor Trial overlays agent `extra_env` onto task execution. Because direct
agents call the model on the host, Loop and Truncated Tools place the entire
timed shell/MCP region inside `task_exec_scope`, an inner Harbor environment
scope. This covers probes, startup, listing, calls and cleanup, including child
cleanup tasks on failure or cancellation. Setup remains a no-op. Future
task-executing ports and optional answer delivery must use this context for
their whole task-operation lifetime, including startup and cleanup. Without
configured answer delivery, Singleshot and Responses perform no task environment
operations.

The mask reserves all configured provider model fields in agent `extra_env`,
derived from Harbor's provider registry: key aliases, explicit or generated
URL aliases, extra fields and LiteLLM environment inputs, including unused
providers. It also reserves GE's legacy `LITELLM_KEY` and any supplied
agent-specific connection aliases. Other entries with values identical to
nonempty declared keys or sensitive model fields are blanked, even for
one-character secrets. Ordinary URLs, regions, versions and flags do not seed
duplicate detection unless declared as keys or named as sensitive fields.
Unrelated task entries, including distinct task service tokens, remain available.

Only agent-supplied values are inspected; there is no ambient lookup or scan of
the task's lower-layer environment. The original `agent.extra_env`, host model
kwargs and both artifact and Harbor global scrub inputs remain intact. Harbor's
public scope overlays blank strings rather than removing variables. A task token
under a distinct lower-layer provider name is retained, but a lower-layer token
whose name collides with a configured agent model field stays blank during task
execution; this scope cannot recover that lower value. Outer and persistent
values are restored as their respective scopes exit. This fixture-tested
boundary does not qualify live benchmarks or fix obsolete wrapper registrations.

### Optional one-request answer delivery

Singleshot and Responses accept a port-specific `final_answer_path`. `None` is
the default and preserves their existing one-request behavior without any
environment call. A configured destination must be a non-root absolute POSIX
file path with no `.` or `..` path segment, NUL, backslash or trailing slash.
Other uses of consecutive dots in a segment are allowed. It is a path inside
the supplied Harbor environment and is never opened as a host path.

After successful response classification, the adapter writes the exact already
recorded nonblank assistant text as UTF-8 to a uniquely owned temporary file
under the agent logs directory, uploads it once with Harbor `upload_file`, and
removes that temporary file. The upload has its own 60-second bound and uses the
reviewed task-operation credential mask. No newline is added and no whitespace
is stripped. The adapter does not extract boxed values, choose answers from
prose, inspect verifier data, serialize tool calls or rewrite the task.

Configured tool-only output fails because it has no text artifact. Failed,
incomplete, error and cancelled response paths do not upload. Upload failure,
timeout or cancellation prevents completed status, preserves available
sanitized transcript and ATIF evidence, and propagates the original exception.
This environment upload is adapter-owned output transport; model-emitted tools
remain unexecuted. It changes no task source and does not qualify either agent
for live one-request admission.

## Archipelago Singleshot

`archipelago_singleshot.py` directly ports `runner/agents/singleshot_agent/main.py`
and the stream aggregation behavior in `runner/utils/llm.py` from Archipelago
revision `5782671c5bfefb154fd13210b21705feb29e38f0`. It shares the Apache-2.0
license and Harbor model/artifact boundaries described above, but does not
inherit Loop or import the Archipelago runner. Its Harbor import path is
`ge_core.benchmark_agents.archipelago_singleshot:ArchipelagoSingleshotAgent` and
its identity is `archipelago-singleshot`.

Singleshot sends the optional system prompt and Harbor instruction in exactly
one streamed LiteLLM request. The whole request and stream consumption use
`llm_response_timeout` (default `600` seconds), SDK retries are disabled, and
stream cleanup is separately bounded to five seconds so cancellation cannot
wait indefinitely. A cleanup failure stops an otherwise successful run; a
primary request exception or cancellation remains primary with cleanup failure
retained as diagnostic evidence. Streams also fail after 10,000 chunks or 8 MiB
of serialized chunk data.

Supported `orchestrator_extra_args` are the shared completion fields plus
`max_input_tokens` (an integer greater than `1000`) and `tools` (a list of
OpenAI function schemas). The input limit reserves exactly 1000 tokens. Without
an explicit input limit, known model metadata reserves the explicit output cap,
or the model's output cap, plus 1000 tokens. If model metadata cannot be found,
the input is copied unchanged and may reach the provider over its context limit.
A known nonpositive remainder fails before the request. Task MCP configuration
is unsupported and never supplies implicit tools. Trajectory resume is rejected.

Advertised tools are generation schemas only. Any model-emitted tool call fails
the run as `unexecuted_tool_call`, even when text accompanies it, and is never
executed through Harbor or a task client. A native refusal fails as
`model_refusal`. Otherwise nonblank normalized text completes the run. Empty
output is classified from the finish reason as `default_cap_exhausted`,
`unanswered_budget`, or `content_filter`; these are failed runs even when usage
is absent. Unexplained empty output, missing choices and an empty stream are
errors. No classification triggers another model request.

Harbor expresses failed and error termination by raising `RuntimeError` after
persisting sanitized evidence. This differs from the original runner's
scoreable `FAILED` enum and its runner-owned error policy: the direct port does
not manufacture reward zero. Cancellation and primary transport failures retain
their original exceptions. Missing provider usage remains unknown rather than
becoming zero, while reported usage populates `AgentContext` and validated
artifacts.

## Archipelago Responses

`archipelago_responses.py` directly ports
`runner/agents/responses_agent/main.py` and the nonstreaming
`call_responses_api` behavior in `runner/utils/llm.py` from Archipelago revision
`5782671c5bfefb154fd13210b21705feb29e38f0`. It shares the Apache-2.0 license
and Harbor model/artifact boundaries above, but imports no Archipelago runtime.
Its Harbor import path is
`ge_core.benchmark_agents.archipelago_responses:ArchipelagoResponsesAgent` and
its identity is `archipelago-responses`.

Responses sends the optional system prompt and Harbor instruction as `input` in
exactly one nonstreaming `litellm.aresponses` call. The request uses the scoped
Harbor model connection, `llm_response_timeout` (default `600` seconds), and
zero SDK retries. `max_output_tokens` must be a positive integer; `temperature`
must be finite from 0 through 2; `top_p` must be finite from 0 through 1; and
`reasoning` accepts only string `effort` and `summary` fields. Routing,
input, model, stream, timeout, retry, `previous_response_id`, and every other
extra field are rejected before inference.

`tools` is a list of Responses-native dictionaries with a nonempty string
`type`. Native function tools additionally validate their name and the types of
description, parameters and strict fields; LiteLLM remains responsible for
provider-specific tool kinds and values. The dictionaries are forwarded
unchanged. Function calls fail as `unexecuted_tool_call` and are never executed. ATIF
tool linkage prefers the recorded `call_id`, falls back to the recorded item
`id`, and never invents an ID. Web search calls are retained as provider-side
events, not represented as Harbor task execution. Optional answer delivery uses
only already recorded text and does not execute these model-emitted calls.

Other documented native output tool events are retained as identified parsed
evidence and also remain unchanged in the raw output. File search, code
interpreter, image generation, native MCP calls/listing, and tool search are
labeled `provider-hosted-action`. Computer, shell, apply-patch, custom-tool,
MCP-approval, and program requests are labeled `client-action-request`; this
agent fails them as `unexecuted_client_action` and does not perform or approve
them. Native call outputs and MCP
approval responses are labeled `recorded-action-output`, while dynamic tool
definitions are labeled `tool-catalog-event`. These labels describe the API
boundary and never claim execution by this Harbor agent.

Messages join `output_text` and refusals in source order, retain output-text
annotations, normalize both Responses function calls and generic tool calls,
and join every `reasoning_text` and `summary_text` block as
`reasoning_content`. Parsed output and the raw response are attached to the assistant
record, so unknown output items and provider failure details remain sanitized
transcript and ATIF evidence. Unknown output types are not guessed into text or
tool events and do not by themselves satisfy the nonempty-output guard.

Unlike the pinned source, this port deliberately rejects a successful return
whose output contains neither nonblank text, a function call, nor a recognized
provider tool event. It also raises on every explicit status other than `completed`,
including `failed`, `incomplete`, `in_progress`, `cancelled`, and `queued`, after
recording the available response. An absent status retains source compatibility.
These are explicit Harbor guards, not claims of exact upstream failure parity,
and neither condition generates another model request. Task MCP configuration
is rejected before a model call because the Responses strategy has no task
execution path and must not silently ignore a configured server. Trajectory
resume is rejected.

Completion, guarded provider output, timeout, cancellation and request failure
all persist sanitized artifacts with the actual Responses strategy identity.
Cancellation, timeout and run-fatal exceptions propagate to Harbor. Actual
Responses usage populates shared accounting; absent or partial usage remains
unknown rather than becoming zero. The port performs no task tool call, runner
invocation or framework installation. Its only optional task environment action
is the explicit adapter-owned `final_answer_path` upload described above.

Fixtures qualify parsing, request construction and artifact persistence only.
They do not prove a live native Responses route or qualify this port for catalog
or GUI admission.

## EnterpriseOps decomposition policy

`enterpriseops_decomposition.py` ports the JSON extraction, `SubTask`, plan
parsing and `WorkingMemory` behavior from
`orchestrators/decomposing_planner.py` at EnterpriseOps Gym revision
`271f2c357f763376997dfd16807fcde2474ae41b`. The modified pure policy derives
from that Apache-2.0 source under `vendor/ENTERPRISEOPS-LICENSE` and imports no
EnterpriseOps package, runner, database or LangChain client.

Plan extraction preserves the source precedence for fenced JSON, a generic
fence and an enclosing brace span. A parsed plan retains its exact strategic
plan/rationale concatenation and the subtask list's source order. Plans must
contain two through five subtasks; values outside that range are rejected.

Validation deliberately closes the source's duplicate and unsorted ID gap.
IDs must be unique positive non-boolean integers in increasing source-list
order, but need not be contiguous; each dependency must name an existing lower
ID. Required text, list and member types are checked before any `Subtask` is
constructed, and errors do not include the full response. Required-tool names
remain planning advice rather than an execution allowlist, so this module does
not consult a tool catalog.

Working memory keeps the source last-write-wins merge, contribution-key order,
prompt rendering, empty text and 80-character history-summary truncation.
Incoming values and returned snapshots are deeply copied so separately built
histories cannot mutate shared findings. The helper makes no model request,
task action or environment change and contains no hidden benchmark state.

## EnterpriseOps sequential decomposing planner

`enterpriseops_decomposer.py` ports the default decomposition, executor-subtask
and memory-extraction prompts plus sequential orchestration and deterministic
final output from `orchestrators/decomposing_planner.py` at EnterpriseOps Gym
revision `271f2c357f763376997dfd16807fcde2474ae41b`. The modified direct Harbor
port derives from that Apache-2.0 source under `vendor/ENTERPRISEOPS-LICENSE`.
Its identity is `enterpriseops-decomposing-planner`.

The selected Harbor model first receives the source decomposition prompt as a
single tool-free user message. Its available-tool section preserves the source
name/description lines from the task MCP catalog. Malformed plan content and
provider failures are retried up to three attempts with the source one-second
asynchronous delay. The validated plan uses the
separately reviewed two-through-five-subtask contract.

Validated subtasks execute in list order through one inherited Harbor task
client and catalog. Each starts with a fresh source system/subtask history, all
catalog tools and a copied rendering of current working memory; raw chat from a
previous subtask is never replayed. Executor decisions retain ReAct's three
immediate provider attempts and serial raw-MCP observations. A blank terminal,
iteration exhaustion or ordinary executor failure becomes a failed subtask;
transport failure, outer cancellation and deadline remain run-fatal. The
strict `abort_on_subtask_failure` constructor option defaults to false, and the
per-subtask iteration default is 25. All other accepted configuration, timeout
and safe completion options are inherited unchanged from ReAct.

Each successful subtask makes up to three tool-free extraction attempts over a
copy of its complete history, with a one-second delay after retryable failures.
The extraction prompt summarizes reached tool calls by name and success/error
status; the copied execution history separately retains returned values.
Malformed or non-object extraction output fails that subtask, causing dependent
subtasks to be skipped. Cancellation remains fatal. Nonempty updates merge into
copied working memory with source
last-write-wins behavior.

There is no aggregation model request. The source deterministic headings,
success marks, error lines and final summary are saved as one aggregation
message alongside copied plan, outcome, memory and separate decision/conversation
counters. Partial aggregation evidence is recorded on every policy exit, then
the inherited run writes sanitized native and validated ATIF artifacts once.
An overall run completes only when every planned subtask executed successfully.

This port adds no EnterpriseOps runner, package, LangChain or HTTP benchmark
client, server mapping, environment manager, database lifecycle, alternate
planner provider or custom prompt. Harbor remains the sole owner of task
services, execution scope, trials, grading and artifacts. Fixtures qualify the
policy and persistence boundary only; they do not qualify live model routes,
native task service access, catalog admission or GUI launch behavior.

## EnterpriseOps planner-guided ReAct

`enterpriseops_planner.py` ports `orchestrators/planner_react.py` from
EnterpriseOps Gym revision `271f2c357f763376997dfd16807fcde2474ae41b` under
`vendor/ENTERPRISEOPS-LICENSE`. Its Harbor identity is
`enterpriseops-planner-react`; it inherits the ReAct model declaration,
configuration, task execution, timeout and artifact boundaries described below.

The shared selected model first receives the source planning prompt as one user
message without tools or a hidden system message. The prompt includes the
original system policy, user task and an indent-two JSON rendering of the
Harbor-normalized public catalog: tool name, description and input schema.
Schema cleaning remains limited to copied executor request tools. A nonblank
tool-free plan is inserted verbatim into the source enhanced user template,
then execution begins from a fresh system/user history.

Planner and executor requests share the base policy's three immediate attempts,
zero SDK retries, configured timeout, scoped route and truthful usage. Saved
artifact copies label planning and execution phases; those labels never enter
active model history. An empty tool catalog refuses before planning, and invalid
planner output refuses before task execution. Separate planner providers and
custom planning templates are unsupported. This slice adds no decomposing
planner, registry entry or GUI admission. It uses the inherited source capture
and verification boundary.

## EnterpriseOps ReAct

`enterpriseops_react.py` ports `orchestrators/react.py` and the tool request
policy in `benchmark/llm_client.py` from EnterpriseOps Gym revision
`271f2c357f763376997dfd16807fcde2474ae41b`. The modified direct Harbor port
is distributed under `vendor/ENTERPRISEOPS-LICENSE`; it imports no upstream
runner, LangChain client, HTTP client or database lifecycle.

The agent requires task stdio MCP and keeps one Harbor client, session and
discovery inside the complete masked task lifetime. Harbor owns environment
startup, task services, trials, grading and cleanup. Tools execute serially;
unknown names, malformed JSON and non-object arguments become bounded
observations without a task call. Per-call transport errors become bounded
`tool_error` observations, allowing later siblings and turns to continue;
catalog and startup failures remain fatal.
Ordinary MCP `isError` values remain results. Valid results are retained within
per-result and aggregate byte budgets; malformed, oversized or over-budget
values become small `tool_error` observations. Arguments are never schema-cleaned.

Only model-facing parameter copies receive the source schema normalization.
It preserves multiple `anyOf` and `oneOf` object alternatives, merges compatible
`allOf` objects, supplies object defaults, retains required membership for
nullable properties, and recurses through objects and array items. Unlike the
source helper, malformed containers raise `ValueError` and input definitions
are not mutated.

Each model turn has exactly three immediate application attempts, zero LiteLLM
SDK retries and the configured per-attempt timeout. This intentionally omits
the source LangChain jitter; cancellation is never retried. Usage accounting is
per logical decision; recovered physical retries are not represented separately
and may therefore make provider totals look complete. Blank finals, empty
catalogs, invalid responses and iteration exhaustion fail explicitly. Success,
failure, timeout and cancellation retain
sanitized native history and validated ATIF with the generated run UUID and
source identity. Every run captures and verifies matching source identity. This
slice adds no registry or GUI binding.

### Task MCP transport limits

`HarborTaskTools` supports task-provided stdio MCP servers in POSIX Harbor
environments with Python 3.10 or newer. HTTP, SSE and streamable HTTP
transports remain unsupported; the client does not substitute a gateway or
external benchmark runner. Tool calls are never retried automatically, because
replay could duplicate task mutations.

## Atlas request-history and retry policies

`atlas_messages.py` and `atlas_retry.py` port the request-history and nested
model-request policies from Scale MCP Atlas revision
`f24ba3fb0bfa484c86acb28431fad6d7282455f9`. The source functions are in
`services/agent-harness/src/mcp-agent/agent-evals/agent-eval.ts` and
`services/agent-harness/src/mcp-agent/agent-evals/strategies/litellm-strategy.ts`.
The modified Harbor-side port derives from that MIT source under
`vendor/ATLAS-LICENSE`.

Tool-output capping and old-turn compaction retain the source thresholds,
boundary detection, joined text, exact notices and multipart-versus-string
shape. An overflowing multipart result becomes one text block and drops images,
as the source does. Returned request data is copied, so raw history and the tool
catalog remain unchanged. Python counts and slices Unicode by codepoint; this is
an explicit difference from JavaScript's UTF-16 code-unit length and slicing.

Model request copies set every function tool's `strict` field to false.
String-valued `format` keys are removed recursively only for model names that
start with `fireworks_ai/`; nonstring values and other models are preserved.
An empty system message is prepended only for the exact `openai/gpt-5` model
when no system role occurs anywhere in the request history.

`atlas_completion` accepts only an injected zero-argument async callback. Each
of three outer attempts runs the source's six-attempt inner 401/429 policy;
outer retries cover 500, 502, 503, 429 and timeout shapes. Retry-After seconds,
reset dates, exponential jitter and outer delays retain the source ordering and
values. Invalid, negative or nonfinite retry metadata falls back to bounded
exponential jitter instead of producing a negative or nonfinite sleep. This is
input hardening beyond the source.

All waits use `asyncio.sleep`, stay inside the caller's deadline and propagate
cancellation. The callback owns route resolution, the actual model request,
timeout and usage accounting. These helpers create no Harbor task, environment,
artifact or HTTP client; they perform no task execution, trial lifecycle,
grading, persistence, registry, source-capture or GUI integration.

## MCP Atlas reference agent

`atlas_agent.py` composes the reviewed Atlas request and retry policies as the
direct Harbor class `AtlasAgent`. Its import path is
`ge_core.benchmark_agents.atlas_agent:AtlasAgent` and its existing catalog
identity remains `mcp-atlas-reference`. It derives from Scale MCP Atlas revision
`f24ba3fb0bfa484c86acb28431fad6d7282455f9` under
`vendor/ATLAS-LICENSE`; no source runner, sandbox client or SDK is imported.

The agent requires configured task stdio MCP definitions. One
`HarborTaskTools` client performs one catalog discovery, serial calls and
cleanup inside the complete masked task-operation lifetime. The discovered
catalog is the exact available tool set: the port adds no shell tool, enabled
tool substitution or synthetic sandbox response. Raw definitions remain in
artifacts while copied request definitions receive the reviewed provider
transformations.

Each sibling consumes budget before argument parsing, so malformed JSON,
non-object arguments and unknown names are bounded observations but still count.
Reaching the limit between siblings stops that batch. After the final allowed
tool call, the agent may make one more model request to produce a final answer;
an additional tool call is then rejected before execution. The museum object
tool alone receives `returnImage=false` on a copied argument object; recorded
assistant evidence is unchanged. Task MCP transport failures are fatal and never replayed, while MCP
`isError` remains ordinary evidence.

Optional result capping runs on copied raw MCP content before shared multimodal
formatting. Non-Anthropic images are deferred until every serial sibling has
produced its immediate observation, and prior deferred images are retained if a
later sibling fails. Deferred images survive result capping. Compact mode
replaces images from old turns with omission markers, including deferred user
images and images in old Anthropic tool messages; this Harbor adaptation does
not claim byte-identical TypeScript multimodal compaction.

Each logical decision uses copied, optionally compacted history and the shared
provider transformations. Scoped credentials are resolved before retry or
accounting begins. Every physical retry calls LiteLLM once with SDK retries
disabled. Usage is counted per logical decision, so recovered retries are not
represented as separate model calls and may make returned usage appear
complete. Malformed responses are parsed outside the retry helper and are not
replayed. The class exposes the same
`DIRECT_MODEL_CONNECTION` used by its scoped request resolver.

Supported configuration is exactly `max_turns` (default `256`) and
`max_tool_calls` (`100`) as positive integers; positive finite `timeout`
(`10800`), `llm_response_timeout` (`600`) and `tool_call_timeout` (`60`);
optional positive-integer `tool_output_cap`; and
`context_window_management=None` or `compact`. Shared completion options are
the only extra model arguments. Zero limits, resume, provider/routing overrides
and unknown options are refused.

Completion, failure, timeout and cancellation retain sanitized raw history,
validated ATIF, known usage, attempted-tool and logical-decision counts, the
source identity and a generated UUID. Harbor remains responsible for
environment and service lifecycle, trials and grading. This fixture-qualified
policy is not registered or admitted; live task services, model capability,
answer-delivery requirements and GUI evidence remain separate qualification
work.

A matching binding is captured before MCP construction and reverified only
after cleanup and completed artifact persistence. Source refusal rewrites those
artifacts as failed; provider, transport, cancellation and writer failures keep
precedence while the captured source remains pending.

## MCP Atlas LHAW Python agent

`atlas_lhaw.py` directly ports the Python LiteLLM loop and provider request
transforms from Scale MCP Atlas revision
`5e39dbe398fefccd1590e4f8b2c71a47bca11ec1`, specifically
`services/mcp_eval/mcp_completion/agent_eval.py`, `llm.py`, `schema.py` and the
discovery/filter behavior in `mcp_client/sandbox_client.py`. The modified port
is distributed under `vendor/ATLAS-LHAW-LICENSE`. Its Harbor import path is
`ge_core.benchmark_agents.atlas_lhaw:AtlasLHAWAgent`; its existing catalog
identity remains `mcp-atlas-lhaw-python`. It imports no source package, proxy,
sandbox client, simulator or SDK beyond Harbor's existing LiteLLM dependency.

One required `HarborTaskTools` session performs one discovery, selected-tool
filtering, serial calls and cleanup inside the complete masked task lifetime.
An empty requested list is rejected instead of inheriting the source's
falsy-means-all behavior, and unknown requested names fail before inference.
Task-provided `ask_user` remains an ordinary catalog capability; privileged
simulator context and source HTTP/Redis plumbing are neither accepted nor
fabricated. Harbor continues to own environments, task services, trials,
grading and cleanup.

Copied request tools set each function's `strict` field to false. Except for
self-hosted aliases, Gemini routes remove every recursive `additionalProperties`
key, while Anthropic or Claude routes mark the final tool and the last three
eligible messages for ephemeral caching, or the last four messages when no tools
exist. Eligible messages are
selected by index: this corrects the source's dictionary-equality membership,
which can mark older duplicate messages and exceed its four-block limit.
Eligible multipart messages receive `cache_control` on their last nonempty text
part. Empty content, the raw catalog and stored history remain unchanged.
Full assistant provider fields, including reasoning and Gemini state, remain at
their original message level rather than gaining a source-only
`original_message` wrapper. Internal macaroni/galapagos proxy prefixing is not
ported.

Every turn makes exactly one scoped completion with the configured per-call
timeout and `num_retries=0`; this explicitly disables LiteLLM SDK retries and
adds no application or episode retry. Scoped route resolution precedes usage
accounting, so refused or missing credentials make zero physical calls and do
not fall back to ambient process values. Safe shared completion options are the
only extra model arguments.

Tool-call IDs must be recorded nonblank strings. JSON arguments must decode to
objects, and malformed arguments, unknown tools and task transport failures are
fatal without replay or later sibling execution. Ordinary MCP `isError`
content remains response evidence. Shared MCP normalization retains text and
Anthropic images; non-Anthropic images move after all immediate sibling results.
This is a Harbor observation-boundary adaptation rather than exact parity with
the source sandbox schema. No TypeScript Atlas cap, compaction, museum override,
attempt budget or nested backoff is added.

Supported configuration is exactly positive-integer `max_turns` (default `20`),
`max_tool_calls` (`100`) and `max_tool_output_bytes` (32 MiB); positive finite
`timeout` (`10800`), `llm_response_timeout` (`300`) and `tool_call_timeout`
(`60`); plus `enabled_tools=None` or a nonempty list of unique nonblank names.
Resume, second-provider controls, routing bodies,
simulator values and unknown options are refused. Missing choices, malformed
responses, blank finals and turn exhaustion fail explicitly, correcting the
source's silent blank/exhausted success. Every exit retains sanitized native
history and validated ATIF with one run UUID, selected definitions, exact
source identity, actual usage completeness and logical decision count. Local
tests do not establish live-model, native-task, registry, admission or GUI
qualification.

Matching source facts are captured before MCP construction and stay pending
through selected-catalog cleanup and completed persistence. Final verification
marks them complete, or source refusal rewrites failed status without replacing
an existing provider, transport, cancellation or writer primary.

## APEX-SWE pure policy helpers

`apex_swe_policy.py` ports the prompt construction, action-format precedence,
completion markers and in-memory todo behavior from APEX-SWE revision
`7cfa580dd59704ff15cf558bda80257c23b6cb04`, specifically
`integration/src/utils/prompt_utils.py`, `tools/tool_executor.py`,
`tools/todo_tool.py` and `harness/multi_step_runner.py`. It derives from that
MIT source; the redistributed notice is `LICENSE-MIT-APEX-SWE`.

The initial prompt retains the exact source wording and whitespace. It warns
against heredocs and demonstrates Python `-c` and `printf` alternatives. This
policy does not reinterpret authored instructions. It
omits the source's unused working-directory and timeout parameters, and runtime
todo-state insertion remains the future caller's responsibility rather than an
addition to the initial prompt. Episode one repeats the complete initial prompt.
Later episodes carry the current terminal state, optional todo render and
serialized results from actions
executed in the preceding episode.
When the supplied initial text repeats `Note: You have a maximum`, this port
splits only at the first marker and preserves all later task text. The source's
unrestricted split retains only the segment immediately after the first marker
and silently discards subsequent segments; preserving them is an explicit
task-loss correction rather than unchanged source behavior.

Action parsing preserves source order: all nonblank keystrokes first, followed
by the first textually present fallback tier among raw XML JSON, nested XML JSON,
the first fenced JSON array and bash fences. Parsed dictionaries are retained
unchanged; malformed JSON and nonobject array members are skipped. Balanced
nested objects are accepted instead of relying on the source's non-greedy object
regex. Content is capped at 262144 characters and action batches at 100, with
explicit errors before a future caller can execute an oversized batch.

Todo IDs remain monotonic integers and timestamps come from wall-clock time or
an injected test clock. Add, bulk-add, list, status update and deletion preserve
the source results, normalization, partial bulk acceptance, ID-before-title
lookup and render format. Returned tasks are deep copies, and selectors require
an actual integer rather than accepting booleans through Python's integer
subtyping. Invalid value types are handled as rejected input rather than
leaking implementation exceptions. These are corrective isolation and type
safeguards, not claims of unchanged source behavior.

These helpers are pure policy: they declare no model connection and perform no
environment, filesystem, terminal, model, credential, database or network
operation. The source's unused `FileTool` is not ported. A later Harbor agent
may dispatch only terminal and todo actions through its supplied Harbor
environment; model-generated actions must never execute on the General
Environments host. Harbor remains the sole owner of environments, task
services, trials, cancellation, grading and lifecycle cleanup.

### Model and context policy

`apex_swe_model.py` ports the model defaults, context limits, token estimate
and conversation trimming policy from the same pinned APEX-SWE revision,
specifically `integration/src/config/__init__.py` and `utils/llm.py`. It derives
from that MIT source under `LICENSE-MIT-APEX-SWE` and performs no request or
environment operation.

Bare and provider-prefixed model names retain the source temperature, reasoning
and context defaults after the provider route is stripped for policy lookup.
Safe explicit completion fields use the shared direct-port
validation, while reasoning effort is limited to `low`, `medium` or `high`.
Protected route, credential, header, message, tool, retry and `drop_params`
overrides fail openly. The two exact source context-1m models retain their beta
header; Anthropic and Google thinking retain the pinned budgets, and Anthropic
thinking forces temperature 1.

A run on a self-hosted model with sampling set passes `sampling_temperature` and
`sampling_top_p`. They replace the source temperature and any configured value,
except where the policy forces temperature 1.

Reasoning request syntax uses Harbor's pure explicit-route split, loaded
LiteLLM model-cost provider metadata for bare names, and Harbor's pinned alias
metadata. It never constructs or resolves a model connection. This preserves
known bare-Claude and Gemini thinking while permitting scoped gateway routes
that the source's fixed provider-name heuristic rejects. Malformed or unknown
provider metadata uses generic `reasoning_effort`, so unsupported parameters
fail openly instead of triggering credential-capable inference.

Using Harbor's private alias metadata is an explicit pinned-dependency coupling
that must be checked when Harbor is updated; it avoids maintaining a second
alias registry here. This metadata-only selection differs from the source
heuristic but adds no routing or credential policy. LiteLLM otherwise supplies
only context metadata and token estimates; metadata failure falls back to 4096
and content-character estimation remains separate from billable provider usage.

History preparation returns independent copies. The agent first reserves any
configured output-token allowance from the model context. It then budgets fixed
system and current-user messages and keeps the largest complete history suffix
within the remaining 60-percent target; a suffix of zero is an
empty list, correcting the source's `[-0:]` full-history result. Safe histories
over 200 messages retain the last 150, while exactly 200 remain unchanged.
This helper does not mutate supplied history, set LiteLLM globals, enable
`drop_params`, install dependencies, or perform model, filesystem, database,
network, credential, terminal or Harbor environment operations.

## APEX-SWE private terminal

`apex_terminal.py` ports the persistent send, wait, visible-capture and
incremental-snapshot behavior from APEX-SWE revision
`7cfa580dd59704ff15cf558bda80257c23b6cb04`, specifically
`integration/src/tools/terminal_tool.py` and
`integration/src/utils/terminal_manager.py`. It derives from that MIT source;
the redistributed notice is `LICENSE-MIT-APEX-SWE`.

`ApexTerminal` is one concrete Harbor task tool, not an environment or terminal
framework. The owning direct agent must keep its entire lifetime, including
preflight and child cleanup, inside `task_exec_scope(environment,
self.extra_env)`. Its constructor only validates a positive finite deadline and
allocates local names. Entering checks for preinstalled `tmux`, `bash`, `tail` and `rm`; a missing
prerequisite fails without package installation, a stateless-shell
fallback or source-manager reuse.

Each instance creates one UUID-named private tmux server with `-L`, ignores task
and user tmux configuration with `-f /dev/null`, and starts one 160-by-40 bash
pane in `/app`. The private server alone receives a 2000-line history limit.
The installed Harbor `TmuxSession` is intentionally not used: its installer,
shared default-server option and recording behavior violate this boundary.
Cleanup kills only this private server, uses a copied caller context and a
10-second bound, and preserves an earlier startup, command or cancellation
failure over a secondary cleanup failure.

Model command text is checked for type, blank input, NUL and a 65536-UTF-8-byte
maximum. It is shell-quoted as data into a uniquely named private tmux buffer,
pasted with buffer deletion, followed by a unique completion signal, and never
interpolated as Harbor orchestration syntax. The wait uses `tmux wait-for`
without `-S`, through both the Harbor deadline and an asyncio deadline. This
corrects the source wait path, which sends instead of waiting. Uncertain
completion fails and tears down the server without replay, recovery or an
inferred shell status.

A command given a `duration` also sends a second signal, on a token only the
final-step wait ever waits on, because the foreground `wait-for` client can outlive
an expired duration and consume the first signal. That final wait blocks on each
pending action's token under the tool deadline and reads the statuses once.

A completed `execute` result reports the model command's actual shell
`exit_code` and sets `success` from that value. The separate completion signal
only establishes that the status was captured. Visible output keeps the source's
10000-byte head-tail policy and exact omission wording, including UTF-8 boundary
handling. Snapshots retain the source's first-screen prompt, incremental suffix
prompt and visible fallback. The full capture is bounded by the private
2000-line history, while returned snapshot text adds a 200000-character cap
with an explicit omission marker; this is a corrective resource guard over the
source's unbounded next prompt.

The recording Harbor fixture verifies transport construction, ordering,
failure handling and cleanup isolation. It does not establish compatibility
with a live tmux binary, native APEX-SWE tasks, registry admission or GUI use.
The tool installs nothing, records or uploads no terminal log, sources no MCP
configuration, and performs no model call, grading or artifact persistence.

## APEX-SWE direct integration

`apex_swe.py` ports the multi-step text-action orchestration from APEX-SWE
revision `7cfa580dd59704ff15cf558bda80257c23b6cb04`, specifically
`integration/src/harness/multi_step_runner.py` and `integration/src/utils/llm.py`.
It derives from that MIT source under `LICENSE-MIT-APEX-SWE`; its Harbor name is
`apex-swe-integration` and its bounded default is 100 steps, replacing the
source runner's unbounded default.

Each decision sends the source prompt as a user message, keeps an optional
Harbor system prompt stable outside source history trimming, and records the
returned text in the next source history. Todo-enabled runs append exactly one
fresh `INITIAL TODO LIST` section, including `(empty)`. After every response,
all parsed actions execute in source parser order. A
completion marker is accepted after those actions succeed and no delayed command
remains; completed responses return without another snapshot. Continuing
episodes snapshot the persistent terminal before building the next prompt. Thus a
completion claim cannot skip commands it already requested, and terminal
actions are never replayed by model retry.

Terminal text actions use only the supplied `ApexTerminal`; todo actions use
only copied in-memory `ApexTodo` state. File and unknown actions produce a
source-shaped failure record. Text-provided `duration` bounds the initial wait
and can return a running action
that later polling or final-step waiting completes. Text-provided `timeout` is
ignored, while the explicit Harbor `tool_call_timeout` bounds terminal
transport. No task MCP configuration is accepted because this source policy
communicates through its persistent terminal, rather than silently discarding
task-MCP tools.

One logical response permits at most three `acompletion` attempts, with SDK
retries disabled and a four-second asynchronous wait after attempts one and
two. Authentication, context-window and cancellation errors do not retry. The
port does not invent an output-length exception or an automatic continuation
for a provider `length` finish reason. Blank and non-text answers fail openly;
no-action or unparseable-action text advances through the source snapshot
prompt. Reaching the step or outer time bound is a failure even though the
source runner prints a generic completion message after its loop.

Provider-reported usage alone populates Harbor counters. Source context-token
estimates are used only for capacity management, and incomplete provider usage
remains explicitly unknown. Native transcript evidence retains a bounded
projection of the first response
choice and selected provider fields, plus parsed actions and bounded action
results, without inventing ChatCompletions tool-call IDs. Every exit writes scrubbed native and
validated ATIF artifacts; provider exception text is not turned into a task
observation, and a primary policy, terminal, deadline or cancellation failure
takes precedence over secondary artifact failure.

Harbor remains the sole owner of the environment, trial, cancellation, grading
and service lifecycle. The complete terminal lifetime, including prerequisite
checks and child cleanup, is inside the model-masked task execution scope while
model requests still resolve from the original scoped configuration. The port
does not import or install the upstream runtime, launch Docker or Compose,
mutate a git baseline, source MCP configuration, execute a host subprocess,
run a verifier, or access hidden solutions. Preinstalled `tmux`, `bash`, `tail`
and `rm` in a Linux task environment are explicit prerequisites; there is no
installer or
stateless-shell fallback.

The bounded fixture coverage establishes source-shaped request history,
ordering, retry, usage, isolation, cleanup and artifact behavior. It does not
claim native benchmark qualification, live-task compatibility, a benchmark
score, registry or GUI admission, stack publication, or a live tmux/model run;
those remain later integration gates.
