# Benchmark-authored agents for Harbor

These are maintained ports of benchmark authors' decision policies into Harbor
`BaseAgent` classes. Harbor owns environments, trials, cancellation, grading and
results. **Do not install Archipelago, its runner, or another benchmark runtime.**

Direct implementations use the supplied Harbor environment and task-owned tools.
They do not require the research HDD or an upstream checkout.

## Reviewed direct policies

Module names below are relative to `ge_core.benchmark_agents`. This is code
review/fixture status, **not** live qualification or GUI availability.

| Harbor identity | Module | Distinguishing policy |
| --- | --- | --- |
| `archipelago-loop` | `archipelago_loop` | Iterative model/tool execution |
| `archipelago-loop-truncated-tools` | `archipelago_truncated` | Loop with source tool-output truncation |
| `archipelago-react-toolbelt` | `archipelago_toolbelt` | Dynamic tools, todo state and context compaction |
| `archipelago-singleshot` | `archipelago_singleshot` | One streamed Chat Completions request |
| `archipelago-responses` | `archipelago_responses` | One native Responses request |
| `mcp-atlas-reference` | `atlas_agent` | Atlas request transforms, limits and nested retries |
| `mcp-atlas-lhaw-python` | `atlas_lhaw` | LHAW tool selection and provider request transforms |
| `enterpriseops-react` | `enterpriseops_react` | ReAct with source schema handling |
| `enterpriseops-planner-react` | `enterpriseops_planner` | Plan once, then execute with ReAct |
| `enterpriseops-decomposing-planner` | `enterpriseops_decomposer` | Sequential subtasks with extracted shared memory |
| `apex-swe-integration` | `apex_swe` | Persistent terminal text actions and optional todo state |
| `enterprisebench-react` | `enterprisebench` | Separate think/action requests and source replay policy |

Handbook awaits its agent-only dependency decision; the old wrapper is not a
substitute. Other surveyed strategies remain research-only unless explicitly
ported and qualified.

## Contracts and limits

- Model requests use the existing scoped LiteLLM/Harbor model declaration.
  Ambient worker credentials are not a fallback. Codex OAuth stays on the
  existing Codex route, not on arbitrary policies.
- Task actions run only through Harbor. MCP-based ports use task-provided stdio
  definitions; HTTP/SSE/native benchmark services are not supplied here.
  Terminal-only or one-request policies refuse unsupported task-MCP settings.
- Constructors implement or explicitly reject configuration. Do not carry old
  wrapper kwargs, recovery policies or runtime settings into a direct port.
- Singleshot and Responses support opt-in `final_answer_path` delivery through
  Harbor. No path is enabled by default; follow the selected task's output contract.
- Direct runs write sanitized native `transcript.json` and schema-validated
  `trajectory.json`, plus available actual usage in Harbor `AgentContext`.
  Missing provider usage remains unknown, not estimates presented as billing.
- APEX's terminal helper requires preinstalled `bash`, `tmux`, `tail` and `rm`.
  It owns a private tmux server inside the supplied environment and never
  installs a terminal runtime.

See [PORTS.md](PORTS.md) for source revisions, exact policy differences, supported
options, artifacts and prerequisites, and [vendor/README.md](vendor/README.md)
for source-license mapping.

## Qualification and delivery

Deterministic tests establish policy and boundary behavior, not benchmark scores.
Run the direct-port suites and shared task-tool coverage with:

```sh
uv run --project packages/ge-core pytest \
  packages/ge-core/tests/test_*_port.py \
  packages/ge-core/tests/test_harbor_task_tools.py
```

That is deterministic fixture evidence. The repository does not yet contain a
direct-port qualification report with live-model scores. Registry admission,
native benchmark compatibility, external-service runs and GUI select-to-results
remain separate gates. Oracle controls and old runner-based results do not
qualify a direct policy.

The final deliverable omits obsolete wrappers/installers, retains licenses and
normal authorization/spending checks, and is submitted as regular unmerged
Graphite PRs for Dave's review.
