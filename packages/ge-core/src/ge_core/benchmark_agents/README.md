# Benchmark-native Harbor adapters

These adapters are **unvalidated** until actual Harbor trials produce evidence
for a benchmark, environment image and model route. Unit tests exercise the
boundary contract; they do not establish benchmark compatibility.

## Archipelago

Build `install_archipelago.sh` into a Linux task image with git, uv and Python
3.13 available. It fetches immutable upstream revision
`5782671c5bfefb154fd13210b21705feb29e38f0`, installs its frozen dependency lock
into `/opt/ge-agents/archipelago/source/agents/.venv`, and verifies all five
entrypoints import. The source checkout remains in the image because upstream
packaging does not include all runner subpackages. No local HDD paths or
upstream dependencies are required in the GE worker. The task image digest,
including the interpreter and uv toolchain, must be pinned in validation
evidence; the recipe alone does not pin the base image or platform toolchain.

Harbor custom import paths are
`ge_core.benchmark_agents.archipelago:ArchipelagoLoopAgent`,
`ArchipelagoTruncatedToolsAgent`, `ArchipelagoReactToolbeltAgent`,
`ArchipelagoSingleshotAgent`, and `ArchipelagoResponsesAgent` (same module).
Responses is a direct adapter to shipped upstream code absent from its registry.
No agent implementation or native defaults are copied or approximated.

Pass `agent_config_values` and `orchestrator_extra_args` as Harbor agent kwargs
to retain upstream settings, plus optional `system_prompt` and `timeout_sec`
(default 10,800 seconds). Harbor instruction becomes the final initial user
message. Existing native timeout, step, truncation, compaction, accounting and
termination behavior remains upstream's responsibility. The outer timeout also
bounds native code that exceeds its internal limits. For Loop and Truncated
Tools, an empty terminal assistant reply is separately classified as
`runtime_status=incomplete` and raises at the Harbor boundary, even when the
native status says `completed`. The original status, messages and usage remain
intact. This guard covers empty replies, not every partially truncated answer;
it does not repair malformed tool arguments or resume an upstream loop.

### Explicit malformed-call regeneration

For Loop and Truncated Tools **Chat Completions** routes only, set the Harbor
agent kwarg `tool_call_recovery=true` to enable GE's
`regenerate-invalid-tool-calls-v1` compatibility policy. It is **off by default**
and changes model interaction; recovery-enabled results must not be presented
as unmodified upstream-agent results. The pinned upstream files remain unchanged.

Before upstream sees a response, the wrapper checks that every tool call has
arguments containing a valid JSON object. If any fails, the entire response is
withheld: no sibling call executes. The model receives the rejected response as
plain text with feedback and may regenerate at most twice per native step.
Nothing repairs arguments, alters commands or relaxes the tool schema. Three
invalid responses fail the run; provider errors and cancellation propagate.

`native.json#recovery` retains rejected messages and raw usage. Agent metadata
and ATIF extras identify the policy, discarded-response count and usage totals.
Harbor token counters include known discarded usage; unknown counters remain
unknown, and cost is unset when a discarded response would make native cost
incomplete. Upstream usage remains verbatim for comparison. Native token/cost
budgets and non-default accounting modes are rejected with recovery enabled
because upstream cannot account for withheld responses. Use gateway-enforced
spend limits and the outer runtime limit; do not treat native step limits as a
total model-request cap. This policy does not add API roster admission.

### Environment and artifacts

Set the optional Harbor agent kwarg `final_answer_path="/app/answer.md"` only
when a converted task explicitly maps a native console response to that file.
The default is `None`: no task file is written. After native completion, the
bridge writes the final response into a missing or zero-byte destination,
without adding model calls or inventing a tool call in the trajectory. A
nonempty agent-authored file takes precedence and is never replaced. Whitespace,
invalid UTF-8, existing files above 8 MiB, symlinks, hardlinks, special files and
missing parent directories fail delivery rather than being silently repaired.
The destination must be an absolute container file path without `..` components.
For terminal assistant messages, delivery reads their actual content rather than
a logging fallback such as Responses' `No text content` placeholder.

`native.json#answer_delivery`, ATIF extras and Harbor metadata record policy
`native-final-answer-file-v1`, destination, source, byte count and SHA-256.
Delivery errors retain native status/usage but set `runtime_status=delivery_error`
and raise at the Harbor boundary. Failed, cancelled, timed-out and empty-terminal
runs do not publish a response. Credential redaction applies to copied native
text. This is an explicit output-contract adaptation, not an upstream tool action
or a guarantee of answer correctness. Use a task-appropriate prompt to explain
the delivery contract; the option itself does not alter the model prompt.

For prose-only tasks, separately require a nonempty prose answer before invoking
the grader. Incidental source-file changes are not a substitute. Keep historical
scores immutable and identify changed verifier/task checksums in new receipts.

Loop, Truncated Tools and ReAct require exactly one `streamable-http` MCP server
in Harbor task configuration, or an explicit multiplexed `mcp_gateway_url` /
`GE_ARCHIPELAGO_MCP_GATEWAY_URL`. The URL must resolve from inside the task
container. The adapter does not create the benchmark environment or aggregate
stdio/SSE servers. Singleshot and Responses remain single API requests.

Use `extra_env` for explicit trial provider credentials. Ambient worker
credentials and unrelated trial environment variables are never forwarded.
`OPENAI_API_BASE` or `OPENAI_BASE_URL`
with `OPENAI_API_KEY` maps to upstream's explicit LiteLLM proxy route; upstream
`LITELLM_PROXY_API_BASE` / `LITELLM_PROXY_API_KEY` are also supported. MCP bearer
and tenancy use `GE_ARCHIPELAGO_MCP_AUTH_TOKEN` and
`GE_ARCHIPELAGO_MCP_ACTOR_ID`. Credentials are never placed in command text or
uploaded input JSON. Native logs/artifacts redact environment API keys/tokens.

Outputs include native JSON/logs, validated ATIF `trajectory.json`, final answer
when upstream emits one, and available token/cost counters in `AgentContext`.
Multimodal content is preserved as JSON text in ATIF and natively in native JSON.
Tool observations retain call associations. Failed/error/cancelled native runs
raise instead of being reported as successful. Cancellation sends SIGTERM to the
dedicated remote process group and attempts artifact collection for 25 seconds;
Harbor environment teardown remains the final cleanup boundary. If upstream is
interrupted before returning, native logs retain progress but token counters and
the full partial conversation may be unavailable.

Runtime setup deliberately fails if the pinned environment is missing. This
prevents undeclared network installs or source upgrades during trials. Packaging
and live benchmark/model trials are still required before roster admission.

## Handbook OpenHands

`ge_core.benchmark_agents.handbook:HandbookOpenHandsAgent` delegates setup and run
to the verbatim upstream Harbor adapter from revision
`86505865fefe4c0565298ec7380498beb87a9049`. The copy and Apache-2.0 license are in
`vendor/`; the byte-identity test prevents accidental changes to that source.
GE supplies scoped credentials through an environment shim, pins the runner,
and adds remote cancellation handling. The upstream OpenHands loop is unchanged.

Run `install_handbook.sh` during the benchmark's single-container image build,
with its adjacent `handbook-requirements.txt` present. This fetches the pinned
runner and installs SDK 1.28.1 using GE's frozen transitive resolution from the
upstream cutoff of 2026-06-17. Pin the final image digest for interpreter,
toolchain and wheel integrity. The installer does not supply Syntara itself:
the image must include `/app/scripts/start.sh`, and each task must contain
`system_prompt.md` beside its `environment/` directory. Compose topologies and
alternate agent log roots remain unsupported by upstream.

The native artifact named `trajectory.json` is a summary, with a separate human
readable transcript; it contains no event-level tool chronology. Consequently
this adapter does **not** claim ATIF support. Usage, termination reasons and
the final answer are preserved. Converting the native OpenHands state into a
complete ATIF trajectory remains an integration follow-up before claiming that
capability. No live Handbook benchmark trial has been validated.

## Verification performed

Frozen Archipelago dependency installation and all five native entrypoint
imports passed in an isolated temporary Python environment. Native-loop probes
run every variant through the boundary runner with model/MCP transports mocked,
covering multiple tool calls, a tool failure, truncation, step exhaustion and
actual ReSum compaction. These probes run with `GE_ARCHIPELAGO_TEST_PYTHON` and
`GE_ARCHIPELAGO_TEST_SOURCE`; ordinary unit tests skip that optional integration
probe when the isolated upstream environment is absent. Handbook SDK 1.28.1
installation and pinned runner import also passed in a separate environment.
These checks establish packaging/adapter feasibility, not a live task/model
compatibility claim.

## EnterpriseOps and MCP Atlas

The three EnterpriseOps orchestrators and Atlas TypeScript loop now have
`BaseAgent` adapters and immutable-source installation recipes in this package.
See the maintained [EnterpriseOps](../../../../../okf/agents/enterpriseops.md)
and [Atlas](../../../../../okf/agents/mcp-atlas.md) pages for task-owned service,
database/image and scoped credential requirements. The recipes do not create
benchmark environments, and no model route is enabled merely by installing them.

Actual pinned-runtime probes cover EnterpriseOps tool routing, planning and
shared subtask memory, plus Atlas tool execution and native limit failure.
Set `GE_ENTERPRISEOPS_TEST_PYTHON`, `GE_ENTERPRISEOPS_TEST_SOURCE` and
`GE_ATLAS_TEST_SOURCE` when running their matching tests. Atlas requires the
upstream Node project to have been installed and built first. All transports in
these probes are deterministic local fixtures, not live benchmark/model proof.

## Game and desktop seams

FM-Bench, ALE Claw and OSWorld helpers are **not** Harbor `BaseAgent` adapters.
Their adjacent `*_README.md` files specify the missing task-owned environment
contracts, dependency/image packaging and native-to-Harbor artifact gaps.
They intentionally have no launch registry bindings. Do not select them in a
Harbor config until full lifecycle integration and representative trials exist.
