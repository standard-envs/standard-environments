# Benchmark-native harness GUI onboarding

Status: approved by Dave in this thread on 2026-09-09; implementation in progress.

## Goal and release boundary

Make benchmark authors' actual agent harnesses usable through the existing GUI:
select a compatible task, harness and model; submit; observe the Harbor run;
inspect its real result and artifacts. Merely listing a disabled adapter is not
completion of this goal.

The first milestone covers the ten existing adapters: five Archipelago variants,
Handbook OpenHands, MCP Atlas Reference and three EnterpriseOps orchestrators.
Each needs at least one retained, runnable task/model pairing. Subsequent
milestones onboard additional candidates from the 26-entry catalog and future
source acquisitions. Research or license-blocked entries do not count as usable.

Local Docker is the first supported execution lane. A pairing cannot be offered
for GCP Batch until its complete image/service topology is available there.
Local image IDs are not evidence of registry availability. Publishing images,
datasets, branches or deployments remains a separate authorized action.

## Existing foundation and gaps

- `ge_core.harbor.custom_agents` already binds ten names to approved imports,
  but `assert_api_agents_admitted` rejects them all.
- `ge_api.services.agents.list_agent_roster` appends ten unavailable rows with
  no credential or model choices; the GUI correctly disables those rows.
- `ge_api.adapters.harbor_roster.credential_requirement_for_agent` also refuses
  them before credential lookup. Removing just one refusal cannot enable a run.
- `ge_core.harbor.harness_registry` already owns retained source/gateway proof.
  `GatewayChannel` already describes model naming, credential environment and
  server-owned agent kwargs. Reuse those concepts instead of a second router.
- Task jobs, retries and run groups freeze Harbor configurations and enforce
  credential/spend constraints. The global roster currently has no task context.
- Runtime prerequisites differ: MCP gateway, native Handbook prompt split,
  Atlas sandbox API, and EnterpriseOps task-owned gym databases and policy.
- Live Archipelago evidence is retained locally. The other adapter families
  have packaging/fixture evidence, not qualifying live benchmark proof.

## Approach and alternatives

Use source-pinned harness declarations plus task-specific launch profiles,
projected through the existing routing registry and shared launch validator.
This adds a reusable onboarding boundary and makes GUI readiness agree with
submission. It does not turn catalog prose into authorization.

Two alternatives were considered. A global switch per harness is simpler but
cannot distinguish an installed runtime from an incompatible task environment.
Ad hoc per-benchmark launch endpoints can encode those differences, but duplicate
credentials, spending, retry and GUI logic for every future dataset. Neither is
the chosen design.

## Harness and task compatibility contracts

The approved binding remains the sole authority for import path and upstream
revision. Extend its declarative facts with the native runtime identity, model
API operation, gateway delivery channel and required environment contract.
The source catalog remains discovery/provenance only.

A server-owned launch profile binds an approved harness to:

- The exact task archive digest and environment/service image identities.
- The runtime build identity and supported execution lane.
- Non-secret adapter kwargs, task prompt boundaries and output-delivery policy.
- References to task-scoped service credentials, never credential values.
- Retained integration evidence for the adapter/runtime/task/model pairing.

Profiles are content-addressed, versioned data loaded through one typed core
interface. They are not arbitrary client-supplied JSON or executable imports.
Task metadata may describe capabilities but cannot declare itself admitted.
Profile changes, source changes and image changes invalidate the corresponding
proof until revalidated. Missing, malformed, stale or incoherent data refuses
launch with a specific reason.

Prepared benchmark variants are new immutable task bundles. Do not rewrite a
published archive or substitute a different task under its existing digest.
Local GUI verification may use private imported copies. No historical trial is
regraded in place, and no source dataset is edited to improve a model's score.

## Model and credential routing

Project custom declarations into the existing harness registry; retain its
freshness, source identity and gateway-proof checks. Keep Harbor factory
discovery unchanged. Unsupported custom names must not fall through to a
credentialless path.

Use the existing LiteLLM route lifecycle and free OpenRouter model catalog.
Respect native model-name and base-URL conventions through `GatewayChannel`.
Chat Completions proof does not establish Responses support: the Archipelago
Responses variant needs operation-specific provider/model evidence. A model
changing or disappearing must not leave a stale selectable combination.

Reuse existing credential resolution, quota, spend reservation, expiry,
revocation and redaction. Agent and judge credentials stay separately scoped.
Codex OAuth stays on its supported subscription route; it is not an API key
for arbitrary native adapters. No ambient worker secrets are forwarded.

## API and GUI behavior

Keep `/agents/catalog` as global discovery. The ordinary roster continues to
report caller-specific routing readiness, with custom entries derived from the
same declarations and evidence as submission.

Add a read-only task-selection compatibility operation for the task workbench
and benchmark launcher. Reuse the existing visible-task/run-group selection
resolver, including all/subset selection against a canonical publication; do
not approximate an entire dataset from the first page shown in the browser.
Resolve caller visibility before returning task or profile facts.

For each harness, return compatibility for the exact selection, supported model
choices, and actionable refusal reasons such as missing runtime, unsupported
model API, missing service credential, unavailable image or incomplete proof.
For a multi-task selection, enable only combinations valid for every selected
task. Do not silently skip incompatible tasks or replace the requested harness.

The shared selector consumes that response in both launch surfaces. Changing
task selection, model or execution lane invalidates prior readiness. While a
check is pending or failed, submission is disabled; late responses for an old
selection cannot re-enable it. Unsupported rows remain visible with their
specific prerequisites. Catalog details show verified pairings and link to an
eligible task, rather than presenting every discovered entry as launchable.

Submission recomputes compatibility before creating jobs, credentials or spend
reservations; browser state is never authority. The same policy applies to
ordinary task jobs, draft runs, retries and run-group children. Run groups
preflight all selected tasks before any child starts allocation. The frozen
execution configuration retains profile identity and resolved non-secret kwargs;
workers verify task/runtime identity again before execution. Retries retain the
original profile identity and cannot silently adopt a newly edited profile.

## Native runtime onboarding milestones

| Family | Required usable pairing and evidence |
| --- | --- |
| Archipelago Loop and Truncated Tools | Import an immutable prepared Handbook/APEX task copy; retain gateway, MCP, output delivery and actual verifier proof for each offered profile. Existing local evidence is input, not global permission. |
| Archipelago ReAct Toolbelt | Real multi-tool task with final-answer termination, tool failure and toolbelt behavior retained. Exercise configured limits and cancellation. |
| Archipelago Singleshot | Suitable text-only task with one native request and real output grading; do not label it an interactive MCP agent. |
| Archipelago Responses | Suitable task and genuinely Responses-capable route; retain request-operation and final-answer evidence. |
| Handbook OpenHands | Native Syntara image, pinned SDK/runner, original system/user prompt split, actual benchmark services and grader. Retain native trace without claiming unsupported ATIF. |
| MCP Atlas Reference | Native sandbox API and task sandbox identity, retained image and real grader. Investigate/remediate the pinned npm findings before admission; record any source/lock change explicitly and regenerate proof. |
| EnterpriseOps, all three variants | Task-owned disposable gym databases, native policy and services, variant-specific planner/subtask traces, aggregate usage, output and actual grader. Never reset shared benchmark databases. |

Runtime installation belongs in bounded image builds, not undeclared network
installs during trials. Models and task services are real for qualifying runs;
fixture transports remain regression evidence only. Harbor owns environment
lifecycle, timeout, cancellation, artifact collection and grading.

## Additional dataset-native candidates

After the first ten, prioritize APEX-SWE integration, EnterpriseBench ReAct and
the separate MCP Atlas LHAW Python harness once their source/license/runtime
contracts are verified. FM-Bench, ALE and OSWorld are distinct environment
integration projects, not simple import registrations. Preserve each upstream
behavior and benchmark identity; do not substitute a similarly named agent.

KramaBench and other entries with unresolved code reuse terms remain explicit
blockers until terms are verified. Gated OSWorld assets require legitimate
access; no fabricated substitute counts as benchmark validation. A blocked
candidate does not stop independent ready candidates. Keep the bounded survey
coverage honest and record newly found harnesses without claiming an exhaustive
review of every file in every repository.

## Verification and completion criteria

1. Test-first core coverage proves profile identity, task/model/lane matching,
   immutable configuration, missing prerequisites and no credentialless fallback.
2. Isolated API tests prove roster/submission agreement, caller visibility,
   group-wide preflight, stale-proof refusal, retries and no spend/credential/job
   side effects for refused selections. Existing Harbor agents still work.
3. Component tests cover ten custom identities, compatible and incompatible
   selections, pagination, model/lane changes, stale responses and errors.
4. Every newly enabled variant has at least one real Harbor benchmark/task run
   reaching its actual verifier, plus relevant timeout/cancellation/limit tests.
   Audit traces, output artifacts and provider usage; a low task score is not
   integration failure, and a high score cannot excuse missing output.
5. Browser verification follows selection through launch and results. If no
   browser is available, keep that acceptance item open rather than substituting
   HTTP/component tests and declaring the GUI finished.
6. Run one live benchmark at a time with explicit memory/CPU/time and gateway
   spend limits. Prefer free models, with bounded cheap-model tests where the
   required protocol is unavailable for free. Never run unbounded CooperBench.
7. Retain reproducible commands, exact image/task/runtime identities, sanitized
   receipts, key cleanup and remaining blockers in the maintained OKF section.

The first usability milestone is complete only when all ten implemented
variants meet these criteria for at least one offered pairing. Source research,
passing mocks, or a disabled GUI row cannot satisfy that milestone. The broader
onboarding goal stays active for additional candidates and real prerequisites.

## Rollout and rollback

Enable profiles individually after retained evidence passes; never clear a
blanket blocker to bypass missing facts. No new database schema is required just
to duplicate runtime declarations; prefer existing immutable job/config storage
and profile artifacts. Retain the profile ID in execution evidence and logs.

After a profile is locally enabled, inspect its first GUI trial through terminal
state for routing, setup, output-delivery and verifier failures. Revoke only that
profile's availability if its identity or runtime contract fails. Preserve its
completed trials, raw scores and failed artifacts. A later deployment needs
explicit authorization, published-image checks and its own validation window.

## Design review notes

The first milestone is deliberately narrower than the complete source catalog.
Global routing proof and task compatibility are separate facts but feed one
launch decision. A trusted profile records compatibility; user task metadata
cannot authorize code execution. No existing adapter is enabled by this design
document. The repo's no-unsolicited-review rule remains in force.
