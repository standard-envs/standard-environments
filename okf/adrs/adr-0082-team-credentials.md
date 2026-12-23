---
type: adr
title: "ADR-0082: Resolve each team seat and judge independently"
description: "Match an exact executable version and route to a role's saved credential, model and reasoning level."
resource: "packages/ge-core/src/ge_core/harbor/provider_support.py"
tags: [adr, harbor, teams, credentials]
status: stable
timestamp: "2026-12-23"
sources:
  - "packages/ge-cli-core/src/ge_cli_core/models/model_providers.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/job_env.py"
  - "packages/ge-cli-core/src/ge_cli_core/team.py"
  - "packages/ge-core/src/ge_core/cli_listing.py"
  - "packages/ge-core/src/ge_core/harbor/launch_options.py"
  - "packages/ge-core/src/ge_core/harbor/provider_support.py"
  - "packages/ge-core/src/ge_core/ports/runner.py"
  - "packages/ge-core/tests/test_team_credentials.py"
  - "services/worker/tests/test_team_gateway_routes.py"
  - "services/api/src/ge_api/db/tables/jobs.py"
  - "services/api/src/ge_api/routers/cli_proxy.py"
  - "services/api/src/ge_api/routers/team_plans.py"
  - "services/api/src/ge_api/services/api_proxy.py"
  - "packages/ge-core/src/ge_core/run_plugins.py"
  - "services/api/src/ge_api/services/plugin_runs.py"
  - "services/api/src/ge_api/services/gateway_activation.py"
  - "services/api/src/ge_api/services/gateway_cleanup_predicates.py"
  - "services/api/src/ge_api/services/team_submission.py"
  - "services/worker/src/ge_worker/plugin_runs.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/api/tests/test_team_jobs.py"
  - "services/api/tests/test_team_plans.py"
related:
  - "okf/adrs/adr-0040-cli-api-proxy.md"
  - "okf/adrs/adr-0066-grader-credential-boundary.md"
  - "okf/adrs/adr-0068-reasoning-effort-on-every-gateway-route.md"
  - "okf/adrs/adr-0070-compaction-and-window-outside-scoring.md"
  - "okf/adrs/adr-0080-hosted-team-harness-execution.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1073"
  - "https://linear.app/standard-environments/issue/STA-1070"
---

# ADR-0082: Resolve each team seat and judge independently

For [STA-1073](https://linear.app/standard-environments/issue/STA-1073),
each model-backed seat needs its own funding choice, including a seat
that starts on a message. Two seats using the same model may spend on
different accounts. The judge has a separate selection and lifetime.

## Decision

`resolve_team_seat` takes a member and either a saved credential ID or a
complete catalog selection. A credential alone keeps the task's runtime.
A replacement supplies the harness, model and reasoning together. A script
takes no model, reasoning or credential. The caller must supply the chosen
ID and role explicitly. There is no host login or first-seat fallback.

`TEAM_CLI_CAPABILITIES` records the exact versions the resolver recognizes.
These rows describe compatibility. The operator still needs to approve
the executable and prove its credential transport before launch.

| Executable and version | Funding and protocol | Explicit effort |
| --- | --- | --- |
| `claude` or `claude-code` 2.1.348 | Anthropic key, subscription or proxy over Messages | `--effort` |
| `codex` 0.178.0 | OpenAI key, subscription or proxy over Responses | `-c model_reasoning_effort=…` |
| `agy` or `antigravity-cli` 1.4.2 | Google key for native `gemini-api://gemini-…`, Antigravity subscription, Antigravity proxy or gateway with an OpenAI key. The last two use the OpenAI wire. | `--effort` |
| `cursor-agent`, `grok` or `grok-build` 2.0.21 | xAI login over Responses or xAI proxy over chat completions | `--reasoning-effort` |
| `pi` 1.10.0 | DeepSeek key through the gateway or DeepSeek proxy over chat completions | `--thinking` |

Keep Claude and Codex keys on their native routes. A replacement must
name `litellm` for a gateway key and omit it for other modes. A proxy
requires explicit protocol evidence as well as its model list
([ADR-0040](adr-0040-cli-api-proxy.md)). A gateway or proxy uses the
harness's registered channel, including Grok and Pi's chat settings.

Match a fresh catalog without a reported failure to the selected provider
and credential ID. When several logins share a stored listing, the API
returns a catalog with the selected sign-in's ID.

Codex and Antigravity CLI listings must name the requested release.
When `agy` uses a Google key for Gemini, the resolver still checks the
executable version but reads an HTTP listing. HTTP and proxy listings
have no release and must name the provider on the model.

Require one available match by full ID or canonical Harbor name.
Keep the original request alongside the resolved ID. Reject self-hosted
aliases even inside provider and judge routes.

A listed set of tiers requires an explicit selection. A Grok or Antigravity
login can name a listed tier in the model suffix, as can a Grok proxy.
A conflicting effort fails. Native Gemini keeps the suffix in its model ID.
Apply Harbor's option checks and intersect gateway and proxy choices with
the model's tiers ([ADR-0068](adr-0068-reasoning-effort-on-every-gateway-route.md)).
Only `reasoning_effort` maps to a team seat option. Keep compaction and
context windows out of the team picker and scoring ([ADR-0070](adr-0070-compaction-and-window-outside-scoring.md)).

## Judge and execution boundary

`resolve_team_judge` uses the reviewed RewardKit selectors and a judge
credential. A CLI judge needs a supported judge harness, version and model.
Grok's run support grants no judge access. A routed judge names its key's
model through `openai/byok/<provider>/<model>` and uses the judge effort
selector. It has no CLI version. Neither path fills in a default effort.

[ADR-0066](adr-0066-grader-credential-boundary.md) still governs raw judge
credentials. Submission and the worker must check ownership of the task or
draft, review acceptance or curated benchmark status, with no admin bypass.
A mode choice alone cannot establish private proxy or gateway protection.

These helpers check supplied facts offline. They do not check vault ownership,
mint keys or start trials.

## Admission, replay and retry

Hosted launches call the helpers for every seat and the judge, on the
credential and list the API reads itself. Agreed at the plan stop on
2026-12-22 for STA-1073:

- A model seat needs a saved credential. There is no owner-funded gateway
  seat and no self-hosted seat in a hosted team.
- An unpicked release is checked and frozen at the reviewed version. A
  picked one must equal it. This does not prove what the image contains.
- The result is frozen on `job_seat_credentials.binding`, beside the key.
  `job_team_seats.options` feeds the public evaluation digest, so a binding
  there would have cost every team trial its evaluation identity.
- An agent retry resolves each seat again and refuses any difference from
  its binding. A seat whose frozen release is no longer the reviewed one is
  refused.
- A repeated launch compares the binding too, but counts a CLI's release only
  when that launch picked one. A newly reviewed release does not refuse it.
- A regrade carries only the judge's credential.

[Run submission](../architectures/run-submission.md#seat-and-judge-credentials-2026-12-22-sta-1073)
lists the refusals. A proxy's recorded family is the only protocol evidence
stored, so Responses support is still unproven at admission. The judge CLI's
version is checked but not stored.

## Worker launch

Require an explicit execution descriptor to prepare participants. Match
its lineup digest and seat count to the frozen lineup. Check the seat names
against the roster and the credential routes against the CLI registry.
Refresh distinct sign-ins in one locked batch, even when seats share one
with each other or with the judge. Resolve the judge from its own selector
and credential. A regrade needs no participant grants or descriptor.

Store the job's single `credential_source` with the participant grants.
Following the OAuth-first rule (R24), record `byo_oauth` if any model seat
uses a sign-in, otherwise `byo_api_key` for native, proxy and gateway keys.
Each seat keeps its own binding. With no model seats, use the independent
judge's tier when present. A regrade keeps the judge's tier.

For CLI API proxy seats and verifiers, `ProxyUse.team_seat` and
`ProxyUse.team_judge` sign `job_id`, `workflow_run_id`, `role`, `seat`, one exact model slug,
`channel`, and explicit `protocol`, keeping public proxy keys mediated through
`/cli-proxy` and enforcing active attempt, binding match, exact model, and
protocol operations (including explicit native Gemini
`/v1beta/models/{model}:{action}`) fail-closed ([ADR-0040](adr-0040-cli-api-proxy.md)).

Team preview uses stored prices
and leaves self-hosted seats and judges unpriced. It cannot prove access.
[ADR-0080](adr-0080-hosted-team-harness-execution.md) defines when Batch admits a team.
A Spot replacement receives a new job ID and resolves its grants again.
Regrading retained output uses the judge alone.

## Private seat transport

For STA-1073, the worker puts the admitted protocol and client model in
the [private seat grant](../architectures/two-vm-gcp-batch.md#hosted-team-wire-format).
The operator can route the call using that grant alone. CLI sign-ins keep
their existing credential format and carry no API transport binding.

Direct and mediated calls keep the client model upstream. Direct Anthropic
Messages and native Gemini use the provider key header. Direct OpenAI
Responses uses bearer authorization. A mediated seat uses a bearer grant
and the platform relay URL, even for a public proxy. Native Gemini has
no BYOK route. The reviewed registry still admits native Gemini with
a Google key. Relay support alone does not admit a Gemini proxy seat.

For BYOK the worker removes the provider prefix from the frozen model
to get the client ID. The gateway serves the seat's distinct alias from
`cli_model`. Use the lane's HTTPS gateway origin and the virtual key as
a bearer token. Keep the CLI protocol even when two CLIs use the same
gateway protocol.

## Gateway keys for hosted seats

For STA-1073, give each BYOK seat a virtual key for one served model.
Use the existing role table. The job UUID identifies the attempt and
`seat/<seat_name>` identifies the seat, even if its name is `judge`.
The slash keeps these roles separate from plugin roles. The judge keeps
its own key and lifetime.

Two seats on the same credential and upstream model share the gateway's
private login entry. Each has its own served alias and price record.
The payer must own the credential, so the same submitter can pay for both
seats at the same rate.

The worker shares [seat activation](../architectures/platform-gateway.md#hosted-team-seat-keys)
with the offline checks. It commits new seat keys after runner preparation,
once it has built the private seat payload. Cancellation or failure during
activation, payload construction or commit triggers cleanup of new keys.

A seat key lives until its job settles, unless its activation fails or it
expires first. The job's judge and seat keys then end together, each revoked on
its own. Revoking a login cancels the active jobs whose own-key seats use it.

Report a team's gateway spend only when the gateway metered every seat that
runs a model. With a sign-in or proxy seat in the team, that spend is unknown
rather than a partial figure.
