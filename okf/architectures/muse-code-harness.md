---
type: architecture
title: "Muse Code Harness: Credentials, Model List and Launch Options"
description: "The muse provider row, Meta credentials, the model list read from Meta's /muse-code/models, launch options, tasks with skills and the unpinned install."
resource: "packages/ge-cli-core/src/ge_cli_core/models/model_providers.py"
tags:
  - architecture
  - harbor
  - agent-harness
  - muse-code
  - meta
timestamp: "2026-12-14T02:15:51Z"
status: stable
sources:
  - "packages/ge-cli-core/src/ge_cli_core/models/model_providers.py"
  - "packages/ge-core/src/ge_core/models/credential.py"
  - "packages/ge-core/src/ge_core/adapters/model_catalogs.py"
  - "services/api/src/ge_api/services/model_catalogs.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/model_shapes.py"
  - "packages/ge-core/src/ge_core/harbor/provider_support.py"
  - "packages/ge-core/src/ge_core/harbor/reviewed_hosts.py"
  - "packages/ge-core/tests/test_muse_models_catalog.py"
  - "services/api/src/ge_api/adapters/harbor_roster.py"
stale_after: "2027-04-28T00:00:00Z"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/architectures/harbor-fork-chain.md"
  - "okf/architectures/run-submission.md"
  - "okf/adrs/adr-0012-user-model-lists-on-main-vm.md"
depends_on: []
implements: []
supersedes: []
---

# Muse Code Harness: Credentials, Model List and Launch Options

The [CLI API proxy provider list](../adrs/adr-0040-cli-api-proxy.md) excludes
Meta. The registry's `cli_kinds` returns the two native Muse credentials.
Muse has no compatible proxy channel for another provider's credential.

muse-code runs on a Meta API key or, since 2026-11-21, a `muse login` sign-in, through
the `muse` provider row (`meta/` model prefix, credential provider `meta`, kinds
`oauth_subscription` and `api_key`, run surface only). The row's `access_mode` stays
`api_key`: `build_model_catalog_service` skips a `USER_LISTED` row before it reads the
mode, `credential_scope` holds the row's preferred runnable credential of either kind,
and `_is_own_key_row` needs a row with no harness. The roster offers both
kinds by reading them off this row: `harness_credential_kinds` in `provider_support.py` takes
every harness's kinds from its provider row, and a harness with no row gets an API key
only. A key reaches the run as
`META_API_KEY`, a sign-in as the `MUSE_AUTH_JSON` file the runner names in
`MUSE_AUTH_JSON_PATH`, and each kind's `env_for` unsets the other's variables and
`MUSE_CODE_BASE_URL`, so the CLI reaches its native endpoint (no base-URL override).
Harbor seeds the file only without a key (harbor-patches#106), just before the CLI runs,
and removes it once the CLI ends, so the verifier cannot read it (harbor-patches#107,
[harbor-fork-chain.md](harbor-fork-chain.md)). Since 2026-11-28 the model list is the
one `muse` itself reads, `GET https://api.meta.ai/muse-code/models` (`MuseModelsCatalog`,
listing kind `models_api` like grok-build's). Each credential keeps its own unversioned
list (`per_credential`), because Meta grants models per account, and admission checks the
launching credential's list. A key is sent as the bearer. A sign-in sends its `providers.meta.api_key`, because
that endpoint answers 401 to the sign-in's `access_token`. A sign-in with no
`api_key` lists as `credential_unusable` without a request. Each request carries
`x-client-id: tbh:exec`, as `muse exec` does. The body lists every Meta model with its
`metadata["muse-code"]`; the row keeps the ones the CLI's picker shows (not hidden,
tool-calling, text output, not a `-contributor` twin): muse-ember-1.0, muse-wonder-1.0,
muse-spark-1.3 and muse-spark-1.2 on 2026-11-28 (fixture
`meta-muse-code-models-2026-11-28.json`). A model's efforts are its listed `variants`
that `MUSE_CODE_EFFORT_VALUES` holds (Meta's `max` is dropped: the CLI takes it, but
Harbor's `MuseCodeOptions.reasoning_effort` refuses it), its default effort is
`options.reasoningEffort`, and its context length is `limit.context`. The agent card
lists the stored models under `meta/` like any listed harness, with no model until the
sweep stores a list. Admission refuses a `meta/<slug>` the launching credential's
stored list does not hold (`_listed_for_admission`). A launch that names no model runs
the CLI's default, as it does on every harness. Until 2026-11-28 the model was free text
admitted by shape (`CatalogSource.SHAPE_ADMITTED`, a `prefix` on the roster's catalog and
a text field on the card); that source, the `prefix` field and the text field are
removed. The launch options are `reasoning_effort` and `max_model_steps`; since
2026-11-28 the row binds `reasoning_effort → efforts` (`effort_agent_kwarg`), as codex's
and grok-build's do, so a launch takes only an effort the picked model lists (`ultra`,
a CLI level no listed model has, is refused). The gateway route stays blocked: no retained
smoke run proves `MUSE_CODE_BASE_URL` (`gateway_blocker` in `provider_support.py`).

Muse Code's install is not pinned: no `HarnessRelease` row pins or verifies it, so a
launch cannot pick a version and no page calls the install pinned. Since 2026-12-08
(harbor-patches#135) Harbor reads the stable release from
`https://api.meta.ai/muse-code/channels/muse-stable` on its own host, and the sandbox
downloads that release from `lookaside.facebook.com`. Before that Harbor piped Meta's
`install.sh` into `bash`, which read `api.meta.ai` from the sandbox during setup. That is
the model host, open only while the agent runs, so no allowlist task could install Muse.
`REVIEWED_HOSTS` records the native model host `api.meta.ai` and still lists `dev.meta.ai`
at setup: runs launched before 2026-12-08, and their retries, carry it, and
`evaluation_config` sets a run's setup hosts aside only when some row lists each one.

A task with a `skills_dir` runs since the same change. Harbor already copied the skills to
`$XDG_CONFIG_HOME/muse/skills`, but `MuseCode` did not declare the `skills` capability, so
the trial refused the task before the agent started: all 20 trials of a code-review
benchmark run on 2026-12-07. Whether Muse loads that folder on its own is not verified.

The owner accepted the unpinned install on 2026-11-21, and the Muse Code row's comments in
`model_providers.py` and `reviewed_hosts.py` record that ruling.
