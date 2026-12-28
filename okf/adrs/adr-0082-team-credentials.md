---
type: adr
title: "ADR-0082: Resolve each team seat and judge independently"
description: "Match a role's harness, saved credential, model and reasoning level by the rules of an ordinary run."
resource: "packages/ge-core/src/ge_core/harbor/provider_support.py"
tags: [adr, harbor, teams, credentials]
status: stable
timestamp: "2026-12-24"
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
  - "https://linear.app/standard-environments/issue/STA-1072"
---

# ADR-0082: Resolve each team seat and judge independently

For [STA-1073](https://linear.app/standard-environments/issue/STA-1073),
each model-backed seat needs its own funding choice, including a seat
that starts on a message. Two seats using the same model may spend on
different accounts. The judge has a separate selection and lifetime.

## Decision

`resolve_team_seat` takes a member with a saved credential, a named override
or a complete catalog selection. A credential alone keeps the task's runtime.
A replacement supplies the harness, model and reasoning together. A script
takes no model, reasoning or credential. The caller must supply the chosen
ID and role explicitly. There is no host login or first-seat fallback.

A [named override](adr-0063-team-evaluations.md#implementation-boundary) can
name its own `credential_id` beside `override`. Check an explicit effort against
the model and route as for a catalog pick. Inherited effort follows the task
default rules below. If the agent runs its own command, a selected model needs
`{model}`. Check the effort that reaches the CLI after resolving the served
model name. A mismatch with the requested level refuses that seat on every lane.

A seat that names no credential and no gateway gets one from
`select_credentials_for_job`, the function an ordinary run uses. It looks at the
launcher's live credentials of the harness's own provider, leaves out the
judge's, and takes the default one or the only one. Several with no default, or
none, refuse the launch and name the seat. It never moves to the owner's keys.

Two kinds of seat need more than that, decided for STA-1072 on 2026-12-23 so that an
untouched seat runs like a normal run: one whose program several harnesses install, and
one whose harness has no provider of its own, such as `pi`. `_listed_key` checks each
of the launcher's live credentials, except the judge's, with the check a picked one
gets (`_seat_binding`). It keeps those that have a route and whose own list has the
seat's model. The default or only one runs the seat. A key on a `direct` route, which is
an OpenRouter key on Junie, is never chosen: the CLI holds it in the task's container, and
an ordinary run uses it only when it is named.

A credential whose list cannot be read is passed over, the default one too, so another
usable one may run the seat and pay for it. The job stores which one ran
(`job_seat_credentials`). When no other can run the seat, the refusal gives the
unreadable list as its reason instead of a missing credential.

`seat_harnesses` orders the harnesses of a shared program: first the one whose provider
row the model's first word names, then the one that lists the program first. So
`cursor-agent` tries Grok Build first on `grok-4.7` and Cursor first on any other model.
The seat runs on the first harness with a usable credential.

A pick in a `start.sh` run uses the same order to decide whether an agent stays on its own
CLI ([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)). Only the first harness does.

A seat runs on what an ordinary run of its harness runs on: a sign-in, a raw
key or a CLI proxy. The principal ruled this on 2026-12-23 for
[STA-1072](https://linear.app/standard-environments/issue/STA-1072). It replaced
a table of five CLIs, each at one reviewed release.

`team_cli_route` derives the route from the harness rows
(`PINNED_HARNESS_PROVIDER_SUPPORT`) and the provider rows (`MODEL_PROVIDERS`).
A new harness or provider row needs no team edit.

| Route | Credential | Calls |
| --- | --- | --- |
| `login` | A subscription of the harness's own provider | The CLI's own service |
| `native` | A key of the harness's own provider | That provider |
| `gemini` | A Google key on `gemini-cli`, `agy` or `antigravity-sdk` | Gemini's own API |
| `proxy` | A CLI proxy, when the harness can take its key and address (`supports_proxy`) | The proxy, through the platform relay |
| `byok` | A key of a provider the gateway serves, when the harness has a gateway channel | The platform gateway |
| `direct` | An OpenRouter key, when no route above fits and the harness runs OpenRouter models on its own | OpenRouter |

`launch_proxy_supported` serves the launch picker and team admission. A compatible
Claude Code seat can use a DeepSeek CLI proxy. The proxy must serve the API the
harness calls. `offers_proxy` supplies the narrower plugin and refinement choices.

On `direct` the CLI holds the key itself, because it takes no other address.
Junie is the one harness on it today. The rule names no harness: it asks
`harness_accepts_provider` and `harness_key_path_is_reachable`, as the ordinary
OpenRouter route does.

A key of the harness's own provider never moves to the gateway. A replacement
names `litellm` for a `byok` key and omits it for other routes. A gateway or
proxy uses the harness's registered channel, including Grok and Pi's chat settings.

A harness row's `wire` names the model API it calls when that is not the
usual one, which is Messages on an Anthropic channel and chat completions on any other.

A member's `cli` is a harness name or a program in a row's `programs`. When two
harnesses install one program, the credential's provider picks the harness it is
native to: `cursor-agent` is Grok Build on an xAI credential and Cursor on a Cursor
one. When the credential is native to neither, it is the harness that lists the program
first: `kimi` is Kimi Code. Such a seat had to name its harness until 2026-12-23, which
refused an untouched seat that a normal run would start.

A seat is refused when no route exists. Fourteen harnesses have none, because an
ordinary run takes no saved credential for them either.
`test_a_team_seat_refuses_nothing_an_ordinary_run_takes` compares the two rules
for every harness row, so a harness that gains an ordinary route needs a team one.
Antigravity uses its native model catalog on both its sign-in and its own CLI proxy.
Its Google API key route takes supported Gemini models. Ordinary launches, team
seats and run groups exclude foreign proxy credentials and proxy models outside
the harness's native catalog. Team seats also exclude platform gateway routes.

Match a fresh catalog without a reported failure to the selected provider
and credential ID. When several logins share a stored listing, the API
returns a catalog with the selected sign-in's ID.

Codex and Antigravity CLI listings must name a release, and a picked release
must equal it. Other listings have no release, so any pick passes. A listing of a
plain API provider or a proxy must name the provider on the model. A CLI's own listing
need not, also when an API gave it: Claude's, Grok's and Muse's saved before 2026-12-19
name none. A model that names another provider is refused in every listing.

Require one available match by full ID or canonical Harbor name.
Keep the original request alongside the resolved ID. Reject self-hosted
aliases even inside provider and judge routes.

For a self-hosted seat, effort is optional and checked against the chosen deployment
([ADR-0068](adr-0068-reasoning-effort-on-every-gateway-route.md)).
For other catalog seats and the judge, a listed set of tiers requires an explicit
selection, unless the harness can take none of them on that route: Kimi CLI has no
effort setting, so its seat names no tier. An ordinary run follows the same rule
(`effort_option`, `takes_a_tier`). On any route the model can end in a listed tier,
unless the list holds that full name as a model. A conflicting effort fails.
[A seat left on its task's default](#the-effort-of-a-seat-left-on-its-tasks-default)
follows its own rule.
Apply Harbor's option checks and intersect gateway and proxy choices with
the model's tiers ([ADR-0068](adr-0068-reasoning-effort-on-every-gateway-route.md)).
A catalog seat takes every option an ordinary run of its harness takes on that
route, checked by the same `admit_launch_options`: a gateway key takes only
`reasoning_effort`, and a sign-in, raw key or CLI proxy takes all of them.
Compaction is refused on a seat ([ADR-0070](adr-0070-compaction-and-window-outside-scoring.md)).

## The effort of a seat left on its task's default

Decided for [STA-1072](https://linear.app/standard-environments/issue/STA-1072) on
2026-12-24: a team task launches as its author wrote it, so no effort, or lack of
one, refuses such a seat.

| The task gives the agent | What it runs with |
|---|---|
| no effort | none: the CLI's own default |
| an effort its own command has no place for | the level in the model's name, if the command passes that name, else none |
| an effort its command or its model's name takes, listed or not | that effort |
| one level in the model's name and another its command takes | the one the command takes |
| a level Harbor's class for the CLI cannot take | the level in the model's name, else the one its own command passes, else none |

A command has a place for an effort when it holds `{reasoning}`, or `{model}` and a
model name that holds `{reasoning}` or ends in that effort (`used_reasoning`). An agent
with no command of its own keeps the effort it names. `harbor_takes_effort` asks
Harbor's class, because a level the class refuses ends the whole trial before the CLI
starts. The model must still be on the credential's list.

team-harness starts Claude, Codex, Antigravity and Gemini through Harbor's class even
when the task gives them a command, so a command of theirs passes no level. Every other
CLI runs its command and starts with the effort that command passes, else with none.
`launched_reasoning` holds this rule, and the seat row, its grant, the preview and the
runner's log line all use it.

A level that is only in the model's name counts when the command takes `{reasoning}`,
which it then fills, or `{model}`. On a gateway key `{model}` is not enough: the command
gets the served name, which ends in a level only when the key's list holds that name whole.

The grant holds no level that the command does not pass, so Harbor's class is not given
one either. It could hand a level over beside the command, in the environment (Goose,
OpenHands) or in a settings file (Vibe). Which classes do that is not declared for all of
them, so the seat row could not have said what ran.

Cursor lists one name per level (`grok-4.7-high`). An effort such a name already ends in
is not passed to Harbor again (`name_says_effort`).

A seat with no effort shows "default effort". When the team still names a level that
Harbor is not given, the runner logs one line with the agent, the level written and that
the CLI's default runs.
For an agent whose own command passes the level, the line adds "unless the task's own
command passes it": on a saved login team-harness may still start Harbor's class
([ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md)), and only the trial's
log says so.

## Judge and execution boundary

`resolve_team_judge` uses the reviewed RewardKit selectors and a judge
credential. A CLI judge needs a supported judge harness and model.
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

- A model seat needs a saved credential or an explicit gateway pick with none
  ([seats with no saved credential](#seats-with-no-saved-credential)). STA-1072
  replaced the first rule, which allowed neither the owner's keys nor a
  self-hosted model.
- The binding freezes the picked release, else for a catalog seat the
  harness's newest release, else the one the model list was read at. A seat
  that keeps its own command may freeze none. This does not prove what the
  image contains.
- The launch freezes each seat's model and effort once, for the seat row, its
  grant and the team the VM runs. The row holds the model that was admitted, without a
  level in its name (`admitted_model`), and the effort the seat launched with.
  A retry has only that row, so it needs no level that the list may drop
  later. A name the list holds whole (`grok-4.7-high`) stays whole. Rows from
  before 2026-12-24 can still hold a level in the name. Such a row retries
  when that level is its effort too, else while the list names the level. A row
  and grant stored before the grant followed the command can name a level that
  the command never passed. Such a row retries as stored and keeps that level.
- The team keeps the name its author wrote where the seat's command needs the
  level in it, and a level the command fills in that Harbor cannot take. Else
  a level in the name that runs moves to the effort there too.
- The result is frozen on `job_seat_credentials.binding`, beside the key.
  `job_team_seats.options` feeds the public evaluation digest, so a binding
  there would have cost every team trial its evaluation identity. The digest takes a
  self-hosted model's build from the binding.
- An agent retry resolves each seat again and refuses any difference from
  its binding. It keeps the frozen release. When that release has no Codex or
  Antigravity list, the key's newest list decides. The effort is resolved by the
  task-default rule for a catalog seat too, so a level the list gains or loses
  refuses no retry: it runs what ran.
- A repeated launch compares the binding too, but counts a CLI's release only
  when that launch picked one. A newly listed release does not refuse it.
- A regrade carries only the judge's credential.

Package jobs keep gateway seats in the saved launcher configuration. A package
agent retry checks the original submitter, task contributor and Batch lane,
then creates new job-scoped gateway routes from those seats. This applies to
individual and grouped jobs. The CLI proxy a launch fills in for the whole team is kept in the
same configuration, as a reference to the saved login, so a retry uses the one the run had.
See [ADR-0098](adr-0098-launch-from-a-packages-start-sh.md).

[Run submission](../architectures/run-submission.md#seat-and-judge-credentials-2026-12-22-sta-1073)
lists the refusals. Nothing at admission proves that a proxy serves the API
its harness calls. The judge CLI's version is neither checked nor stored.

## Worker launch

Check the stored seat names against the frozen lineup's roster and the credential
routes against `team_cli_route`. A job that stored an operator contract must also
match its lineup digest and seat count.
Refresh distinct sign-ins in one locked batch, even when seats share one
with each other or with the judge. Resolve the judge from its own selector
and credential. A regrade needs no participant grants.

Store the job's single `credential_source` with the participant grants.
Following the OAuth-first rule (R24), record `byo_oauth` if any model seat
uses a sign-in, otherwise `byo_api_key` for native, proxy and gateway keys.
Record `owner_keys` when no model seat has a saved credential. A team that mixes
the two carries the user's label, so the label does not show that the owner paid
for some of its seats. Those seats' rows do: their credential is NULL.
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
It names the saved key each model seat would run on and the effort of a seat left on its
task's command, or the refusal, from the launch's own code over the stored lists
([what the preview returns](../architectures/run-submission.md#team-workflow-preview-sta-1070)).
[ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on) defines when a lane admits a team.
A Spot replacement receives a new job ID and resolves its grants again.
Regrading retained output uses the judge alone.

## Private seat transport

Only a job that stored an operator contract has the transport this section describes.
A team that runs as one ordinary task has no hub relay
([ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-an-agent-runs-with)): a raw key goes straight to its provider.

For STA-1073, the worker puts the admitted protocol and client model in
the [private seat grant](../architectures/two-vm-gcp-batch.md#hosted-team-wire-format).
The operator can route the call using that grant alone. CLI sign-ins keep
their existing credential format and carry no API transport binding. Neither
does a key whose provider has no upstream row (Cursor, Meta): there is no address
to relay to, so the seat's CLI gets the key itself, as in an ordinary run.

Direct and mediated calls keep the client model upstream. Direct Anthropic
Messages and native Gemini use the provider key header. Direct OpenAI
Responses uses bearer authorization. A mediated seat uses a bearer grant
and the platform relay URL, even for a public proxy. Native Gemini has
no BYOK route and takes a Google key. Relay support alone does not admit
a Gemini proxy seat.

For BYOK the worker removes the provider prefix from the frozen model
to get the client ID. The gateway serves the seat's distinct alias from
`cli_model`. Use the lane's HTTPS gateway origin and the virtual key as
a bearer token. Keep the CLI protocol even when two CLIs use the same
gateway protocol.

## Each seat's agent entry

For [STA-1072](https://linear.app/standard-environments/issue/STA-1072), the
worker also puts `run` in each seat's grant: the agent entry an ordinary run of
the same pick gives Harbor. `team_seat_run` builds it from the functions an
ordinary run uses, so the operator can build Harbor's own agent class from it
and needs no table of its own.

- The version and options come from the seat's row, which its page shows. A seat
  on the task's own command has no version there, so none is sent.
- An Antigravity release with no recorded digests is still sent. Harbor's
  installer stops that seat and installs no other release in its place.
- A seat behind the hub gets its harness's gateway channel, or Gemini's own
  variables on the `gemini` route. `{key}` and `{base_url}` mark where the operator
  writes the seat's hub token and the hub's address. No key is in `run`.
- The host lists are an ordinary run's (`run_hosts`), without the address that
  only the hub calls. The setup list also names the hosts of the vendor's install
  script, which a plugin's install line runs
  ([hosts](../architectures/two-vm-gcp-batch.md#a-team-as-an-ordinary-task)).
- In [a team that runs as an ordinary task](../architectures/two-vm-gcp-batch.md#a-team-as-an-ordinary-task)
  the runner fills `{key}` and `{base_url}` with the agent's own key and address, and
  names one of our own harnesses by its class, which is how Harbor finds it.
- An Antigravity or Gemini seat on a Google key may reach Google's API hosts. Harbor's own
  row for Antigravity names no Google key, so `team_seat_run` adds them.

When a seat's own command has a `{model}` and no `{reasoning}`, the CLI asks for
the name with its tier. The hub must accept that name, send the bare model
and set the effort.

## Seats with no saved credential

Decided for [STA-1072](https://linear.app/standard-environments/issue/STA-1072)
on 2026-12-23. A catalog seat that names the `litellm` gateway and no credential
runs as an ordinary platform gateway run does. `_platform_gateway_intent`, which
an ordinary launch calls, admits its harness and model. `team_owner_route` reads
the provider from the model's name.

- **Who may launch or retry one.** The owner (`may_spend_owner_keys`). A self-hosted
  model spends nobody's key, so anyone may use one of their own.
- **What is stored.** `job_seat_credentials` and the seat's gateway route hold no
  credential, and the binding has a null `kind`. The seat keeps the model the gateway
  serves, not the name typed: a typed `self-hosted/x` is served by OpenRouter, so it
  is stored as `openrouter/self-hosted/x` and is the owner's spend.
- **Self-hosted models** (2026-12-24). A gateway seat may pick a model of the launcher's
  own endpoints, with the refusals an ordinary run has. Its binding also freezes the
  gateway entry, quantization, context window, sampling and the load settings that
  define a setup. Columns on `plugin_run_gateway_routes` were the other choice. They
  needed a migration, and no query filters by these facts. A binding stored before this
  has no such record, and its model stays its entry.
- **Lanes.** A team holds one lane for each of its agents on a model, at most all that
  model has, for the whole run. Its agents start together and may all call at once.
  Its agents on one server are counted together, even when they use two of its models.
  A team that is short of lanes on one server waits and holds nothing on the others. Newer jobs leave the free lanes of the full server to it, or a stream of
  one-lane jobs could keep it waiting. [Lane admission](../architectures/run-submission.md#studio-lane-admission-ticket-415-layer-3-of-3-2026-09-16)
  has the rule.
- **Scoring.** Two builds of one model are two setups, as for an ordinary run
  ([seat records](../architectures/run-outcome-classification.md)).
- **Retry.** The seat keeps its model and gets a new gateway key. A seat whose saved
  key is gone is refused. It never moves to the owner's keys: a binding with a `kind`
  was paid for by a key, and a retry needs that same key. A self-hosted model whose
  setup changed is refused, as on an ordinary retry.
- **Price.** The worker reads it at launch, as it does for the platform's own team
  route. A saved key's price is frozen at admission.

## Gateway keys for hosted seats

For STA-1073, give each BYOK seat a virtual key for one served model.
Use the existing role table. The job UUID identifies the attempt and
`seat/<seat_name>` identifies the seat, even if its name is `judge`.
The slash keeps these roles separate from plugin roles. The judge keeps
its own key and lifetime.

Two seats on the same credential and upstream model share the gateway's
private login entry. Each has its own key and price record.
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
A package launcher stores only its selected gateway grants, so the worker
leaves its whole-agent gateway spend unknown. A metered judge is read separately.
