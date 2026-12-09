---
type: research
title: "Direct Harbor harness qualification: 2026-09-10"
description: "Real operator-run results, test reduction, and remaining GUI acceptance."
tags: [agents, harbor, qualification]
status: draft
sources:
  - resource: "cli/src/ge_cli/_gateway_smoke.py"
  - resource: "okf/research/gateway-smokes.json"
  - resource: "packages/ge-core/src/ge_core/harbor/custom_agents.py"
  - resource: "services/api/src/ge_api/services/agent_catalog.py"
covers:
  - "cli/src/ge_cli/_gateway_smoke.py"
  - "cli/tests/test_gateway_smoke.py"
  - "packages/ge-core/tests/test_*port*.py"
generated:
  by: "process:direct-harbor-functional-runs"
  at: "2026-09-29T19:13:00Z"
stale_after: "2027-01-01T00:00:00Z"
related:
  - "okf/agents/README.md"
depends_on: []
implements: []
supersedes: []
---

# Direct Harbor harness qualification: 2026-09-10

All twelve direct policies completed a real-model Harbor trial. Eight passed
their selected task; four completed execution but failed grading. These are
operator transport checks, not GUI-submitted jobs or a benchmark performance
estimate. No Archipelago installation or external runner was used.

Runs were serial, with one task/attempt per job, a 240-second outer timeout and
a model-restricted, short-lived $0.10 key revoked by its LiteLLM token ID in the
cleanup path. When the management origin is IAM-private, the operator supplies
its configured audience-bound identity token alongside the LiteLLM master key.
The timeout covers Harbor submission and trial polling, and mint
and revoke handshakes finish under cancellation so a partially completed
operator command cannot strand a usable key. Submission gets a five-second
post-deadline settlement window to return a handle for termination; after that,
the runner atomically fences any pending process launch or returns an already
published handle for termination before credential cleanup and revocation. Its
daemon-backed operator awaitable also prevents a blocked synchronous preparation
thread from delaying CLI shutdown after rollback, and the rollback wait has its
own one-second bound. An indeterminate mint response is revoked by the already
known unique alias. The tasks were owned copies of
Terminal-Bench's OpenSSL certificate task and AIME 60.
MCP variants expose task tools over stdio; APEX uses the existing terminal image.
Original dataset sources and verifiers were not edited to obtain a pass.

## Observed trials

Ling means `inclusionai/ling-3.0-flash-fin:free`; GPT means
`openai/gpt-4o-mini`. Both were routed through the configured LiteLLM gateway.

| Harness | Task | Model | Reward / error | Trial ID |
| --- | --- | --- | --- | --- |
| archipelago-loop | OpenSSL | Ling | 1 | `6acd31e3-580f-498f-854a-615d0642bc79` |
| archipelago-react-toolbelt | OpenSSL | Ling | 1 | `becac89d-cd00-40ab-ab8d-1bab82cdf953` |
| archipelago-loop | AIME 60 | Ling | 0 | `c36f8cf1-b0a7-4243-bcf9-73e14e6fdf89` |
| mcp-atlas-reference | OpenSSL | Ling | 1 | `e641951d-4cb7-4f09-a54c-55e6cdda66ed` |
| archipelago-loop-truncated-tools | OpenSSL | Ling | 0 | `36d75cbc-b6d5-425d-b185-d9974dd70478` |
| mcp-atlas-lhaw-python | OpenSSL | Ling | 1 | `2f909d10-9e40-4039-acc6-1f2425749893` |
| enterpriseops-react | OpenSSL | Ling | 1 | `fe33f2b5-4212-4efd-9263-c2bf2588e532` |
| enterpriseops-planner-react | OpenSSL | Ling | 1 | `fe3a796d-1bfc-4850-829e-2809052265ab` |
| enterpriseops-decomposing-planner | OpenSSL | Ling | 1 | `dfccc583-3765-4309-b3b3-8897d8e853c2` |
| apex-swe-integration | AIME 60 | Ling | 1 | `aff2c572-e53b-4619-b453-1ebd8331efa5` |
| enterprisebench-react | OpenSSL | Ling | RuntimeError | `1b862d84-c2c7-4301-86ca-bf6f4dd83ff7` |
| archipelago-singleshot | AIME 60 | Ling | 0 | `268e888b-fa1e-4845-a003-c0e869abd8a6` |
| archipelago-responses | AIME 60 | Ling | 0 | `c592c85d-731f-4881-b2a4-07e09c184efe` |
| enterprisebench-react | OpenSSL | GPT | 0 | `9477472b-9341-420d-a5ca-921ed6880b3d` |
| archipelago-singleshot | AIME 60 | GPT | 0 | `d822d907-82b3-4885-a014-344e2d40eabc` |
| archipelago-responses | AIME 60 | GPT | 0 | `8bcbcd5f-4847-4c0d-9322-2def0d55e1db` |

## Failures and limits

- Loop on AIME computed the answer in chat but did not write the requested file.
- Truncated Loop's OpenSSL output passed five of six checks; its Python script
  required `cryptography`, which was absent in the separate verifier environment.
- Singleshot and Responses uploaded their complete prose responses despite an
  integer-only system prompt. AIME's exact-answer check correctly rejected them.
  Its diagnostic misleadingly hardcodes "Got: 204"; the submitted files contain prose.
- EnterpriseBench rejected Ling's empty final content (reasoning-only output).
  GPT completed the policy, but its certificate deliverables failed two checks,
  including a Python dependency absent in the verifier. Reported GPT cost for
  that run was $0.00640875. Some other agent cost fields were unavailable; no
  aggregate cost total is asserted.
- Singleshot/Responses were configured with `final_answer_path=/app/answer.txt`
  and an integer-only system prompt through `--agent-config`-equivalent kwargs.
  The GUI does not yet expose custom kwargs.
- These trials ran before run sampling existed (2026-10-04): EnterpriseBench and
  APEX-SWE used their built-in temperature of 0.1. Their port suites now also
  cover a run's `sampling_temperature` and `sampling_top_p` replacing it; no
  trial here exercised that path.

## Retained evidence and API

The trial IDs above record completed routes, including grade-zero outcomes:
they certify transport, not correctness. The registry retains fourteen of
these real-run records in the active gateway ledger, bound to the final source
hash for each of the twelve direct policies. Full sanitized successful-execution
records are retained in this worktree's ignored
`.ge-data/direct-functional-20260910/`; failed Ling/EnterpriseBench artifacts
remain under `/tmp/ge-direct-functional-0kIrJs/runner/`. These local artifacts
are not published or guaranteed to survive removal of the workspace.

The API returns 58 roster entries by default: 46 built-ins plus the twelve
registered direct policies (53 with 41 built-ins when these runs were made).
`/agents/catalog` returns 72 unique entries: the same 46 built-ins plus all 26
maintained benchmark sources (67 then). Direct import
failures remain visible as blocked catalog entries. GUI select-to-results
acceptance remains unfinished.

## Verification scope

Added test/support code was reduced from 17,920 to approximately 4,200 lines
(over 76% removed), retaining small policy scenarios, credential/cleanup
boundaries and an installed-wheel smoke. Mainline's removed tests were not
restored. The retained functional set passed 44 checks. The operator smoke
suite covers model scope, budget and expiry, whole-run timeout enforcement,
cancellation during key mint and revocation, token-ID revocation, and secret
cleanup. The installed-wheel and focused lint/type checks passed. API and
TypeScript checks belong to later stack layers.

The complete local stack's catalog and task pages returned HTTP 200. This layer
does not expose those pages. Rendered GUI click-through, select-to-results
acceptance and publishing remain unfinished. No automatic merge is authorized.

## Attestation 2026-09-15

The smoke CLI now passes `GE_METER__LITELLM_IDENTITY_CREDENTIALS_FILE` to the identity
provider so the management token never depends on ambient ADC; the 38-agent self-hosted
sweep on Unsloth Studio (ticket 415) ran through this seam. Nothing else on this page changed.

## Attestation 2026-09-29

`test_direct_port_package.py` dropped `test_copied_source_fixture_is_complete`, which
only checked that the fixture's `shutil.copy2` matched its source. The installed-wheel
smoke and the probe-refusal tests this page relies on are unchanged. Nothing else on
this page changed.

The committed ledger now also holds the 17 self-hosted smokes the ticket-415 sweep
recorded on 2026-09-15 (model `sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66`),
copied from the operator's data-dir ledger after each source hash matched the current
registry at pin `104d81c8`; it holds 58 proofs. Nothing else on this page changed.

## Attestation 2026-10-03

`test_gateway_smoke.py`: the two submit-timeout tests with a 2-second hang guard now
take the registry from a module-scoped snapshot of the real `discover_harness_registry()`
instead of discovering it inside the guard, where a cold discovery (about 2.4 s of
litellm import) failed them when run first. Their assertions and the timeout,
rollback and revocation behaviour this page cites are unchanged. Nothing else on this
page changed.

The source library now lists every installed Harbor factory entry plus the 26 maintained benchmark sources. Native row descriptions report original-source availability independently of runtime qualification; the historical execution evidence above is unchanged.

## Attestation 2026-11-16

The installed-wheel smoke this page cites was failing on main for reasons outside the
code under test (#2023). Its Atlas LHAW wire test now records the request through an
`httpx.MockTransport` instead of a loopback server the probe's network guard refuses,
and the probe's `PATH` now carries a link to the `tmux` binary the real-tmux test runs
(`PROBE_BINARIES`) and no other host tool. The probe's guards and its no-skip rule are
unchanged. Nothing else on this page changed.

## Attestation 2026-12-09

The installed-wheel smoke this page cites no longer links `tmux` into the probe's `PATH`: the
final-wait test that ran a real tmux server is now a mocked test, so `PROBE_BINARIES` is empty
and the probe adds no link past the system default `PATH`. The probe's guards and its no-skip
rule are unchanged.
Nothing else on this page changed.
