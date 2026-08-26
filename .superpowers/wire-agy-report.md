# Wiring the agy harness and judge into the platform

Branch `feat/agy-provider`, worktree
`/Users/djb/Projects/general-environments/.worktrees/wire-agy`. Four commits,
not pushed. **Status: DONE.** No phase blocked.

The contract summary written first is `.superpowers/agy-contract.md`; this
report assumes it and does not repeat it.

## The pin

```
harbor            @ git+https://github.com/davidbzyk/harbor-patches@a0d8bd286d9541694fec0fb1e5e5da8969ace0c2
harbor-rewardkit  @ git+https://github.com/davidbzyk/harbor-patches@a0d8bd286d9541694fec0fb1e5e5da8969ace0c2#subdirectory=packages/rewardkit
```

`a0d8bd28` is the head of `fix/antigravity-adapter-and-agy-judge`, five commits
above the fork's `main` (upstream `f03db62f`, still `version = "0.21.0"`).

**The second line is the finding of this phase and it was measured, not
reasoned.** Harbor declares `harbor-rewardkit = { workspace = true }`, a source
that applies only while building inside Harbor's own repo. Installing `harbor`
from git therefore brought the agent adapter and left the judge behind:
`rewardkit.known_agents()` still answered `{codex, claude-code}` after the
first successful resolve, and nothing about the harbor pin would have said so.
Both entries now name the same SHA and `harbor_pin()` refuses a mismatch by
name — half a fork is not a pin.

It sits on `ge-core[harbor]` rather than replacing `ge-criteria`'s
`harbor-rewardkit==0.1.7`, deliberately: `ge-criteria` is installed into task
containers, which hold no credential for a private repo. The container keeps
resolving public 0.1.7, the host resolves the fork.

**uv needed no new auth.** The repo is private and `uv lock` resolved it on the
first try through the existing `credential.helper osxkeychain`. CI and any
other machine will need a token with read access to `davidbzyk/harbor-patches`
(`GIT_CONFIG`/`~/.netrc`/`GH_TOKEN` credential helper) — nothing was made
public.

One build-system change was required: hatchling refuses to emit a PEP 508
direct reference into `Requires-Dist` without
`[tool.hatch.metadata] allow-direct-references = true`.

## Conformance verdict: green

Ticket 002's digest conformance passes against the fork.

```
$ uv run pytest services/api/tests/test_bundles.py -q -k harbor_conformance
....                                                    [100%]
4 passed, 29 deselected
```

Expected, and now checked rather than assumed: the five agy commits touch one
agent adapter and four rewardkit files, none of them
`harbor/publisher/packager.py`.

The identity half of that suite had to change shape. `harbor.__version__` on
the fork still reads `0.21.0`, so version equality would pass while running an
arbitrary tree — the exact silent drift 002 exists to catch. It now compares
PEP 610 `direct_url.json`'s recorded commit against the declared SHA, which is
a strictly finer check.

## The known blocker, and what `pin.py` learned

Ticket 125 called it: `pinned_harbor_version()` fullmatched `harbor==X` and
raised `PinUnreadable` on anything else, which would have taken `ge doctor` and
002's drift check offline.

`packages/ge-core/src/ge_core/harbor/pin.py` now exposes:

- `harbor_pin() -> HarborPin` — the declared pin in either shape. Selects the
  `harbor` requirement **by distribution name**, not by position, because
  `Requires-Dist` order is a build-backend detail and taking the first entry
  worked only while `harbor` happened to sort ahead of `harbor-rewardkit`.
- `pinned_harbor_version()` — still a version string, because its callers need
  one: `harbor_version` goes into every scaffolded `task.toml`, where a SHA
  would be the wrong kind of value. Under a git pin it reads the installed
  fork's version rather than inventing one, and raises when Harbor is absent.
- `installed_harbor_commit()` — the PEP 610 drift check.

`test_git_pin_is_exact` is ticket 125's named acceptance and is present:
`@main`, `@fix/antigravity-adapter-and-agy-judge`, `@v0.21.0`, `@HEAD`, an
abbreviated SHA, and a bare URL with no ref are each refused. A branch is a
range wearing a pin's clothing.

## Behavioural differences the fork introduces

Measured by re-deriving the whole 118 provider-support table from the installed
package source and diffing against the pinned rows.

**No provider gate and no key resolution changed anywhere.** Nothing that was
offerable became unofferable or the reverse. Concretely:

| What moved | Detail |
|---|---|
| 7 module SHAs | `acp`, `antigravity-cli`, `devin`, `grok-build`, `langgraph`, `mini-swe-agent`, `opencode` |
| 2 new agents | `mcode` and `fx` appear in `AgentFactory._AGENT_MAP` (40, was 38) |
| rewardkit `_slugify` | normalises before truncating, was truncating first; `Reward._validate()` now disambiguates the collisions that remain, and never touches an explicitly-set name |
| rewardkit `judges.py` | threads `cwd` into `build_command` |

The 26 upstream commits carried in the fork's base are, on the axis this table
measures, inert. The `_slugify` change is the one real semantic difference our
host-side grading inherits; `packages/ge-criteria/tests` (269) and the five
authoring-criteria suites (76) are green against it.

## Provider-support rows

Two new rows, measured:

- **`fx`** — `CONNECTION_DEFAULT_PROVIDER`, accepts `{vercel_ai_gateway}`, key
  via `MODEL_CONNECTION`. Recorded but offers nothing: we hold no
  Vercel-gateway credential.
- **`mcode`** — `UNDETERMINED`, fails closed. Its `MODEL_CONNECTION` is
  `ModelConnectionSpec(passthrough=True)` with no `default_provider`, so its
  accepted set is Harbor's whole `PROVIDERS` registry filtered at run time by
  `access.api_key` and `access.base_url`. That is a runtime gate, not one of
  the four static shapes this module can read.

And the row that matters:

**`antigravity-cli`** — provider gate `UNDETERMINED` / `frozenset()`,
key_symbol `_resolve_auth_token_path`, key_resolution **`HARBOR_ENV`** (was
`UNDETERMINED`).

The empty provider set is the right answer, not a gap. `run()` demands a
`provider/model` name and then discards the prefix
(`model = self.model_name.split("/")[-1]`), so there is no provider gate to
measure — and `agy` authenticates to Google alone through an OAuth token file
with no API-key path at all, so an `openrouter/...` route would be accepted
here and fail inside the CLI. The credential axis is separately measurable and
reachable: `_resolve_auth_token_path` reads `AGY_AUTH_JSON_PATH` through
`_get_env`, whose first source is `extra_env`, which is the one channel our
credential travels on.

`harness_accepts_provider("antigravity-cli", "openrouter")` is still `False`,
so the OpenRouter offering set is unchanged.

Two count assertions stopped restating a number the tests already held as a
list, which is what made them wrong when the roster grew.

## The credential

`CredentialProvider.ANTIGRAVITY = "antigravity"` — its own provider, not a
Google kind. Three independent reasons, any one sufficient: the token is an
Antigravity OAuth credential whose terms are the principal's, not the
unresearched Gemini subscription terms that keep `(GOOGLE, OAUTH_SUBSCRIPTION)`
refused; it is consumed through `AGY_*` variables no Google-provider agent
reads; and rows already stored as `google`/`oauth_subscription` were registered
under a pair `env_for` refuses, so redefining that pair would make an existing
credential runnable without anybody re-consenting to it.

- `env_for(ANTIGRAVITY, OAUTH_SUBSCRIPTION)` → `{"AGY_AUTH_JSON": <token>}`,
  unsetting `AGY_AUTH_JSON_PATH`, `AGY_FORCE_AUTH_JSON`, `GOOGLE_API_KEY`,
  `GEMINI_API_KEY`. The first two are Harbor's own resolution controls and are
  read *before* anything we set — either inherited from a shell runs a
  contributor's job on the operator's subscription. The Gemini keys go with
  them because the adapter forwards them from the host `os.environ` into the
  container verbatim; they do not authenticate `agy`, which is exactly what
  makes an inherited one dangerous.
- `env_for(ANTIGRAVITY, API_KEY)` raises, with its own reason string: `agy` was
  not left unresearched, it was measured to have no API-key path. A refusal
  that misstates its cause sends someone to read a licence that would not help.
- `local_runner._materialise_agent_credential_files` writes the 0600
  `secrets/agy-auth.json` and sets `AGY_AUTH_JSON_PATH`, exactly as it already
  does for codex. `discard_secrets` already removes the whole directory.
- Migration `125a1b2c3d4e` adds the enum label, following 118's precedent
  (`autocommit_block`, downgrade refuses if rows exist).

The strongest evidence is a test that drives the pinned fork's own adapter:
`test_pinned_harbor_antigravity_uploads_the_host_token_into_the_container`
builds the channel with a hostile `AGY_AUTH_JSON_PATH` and `AGY_FORCE_AUTH_JSON`
already set, calls `AntigravityCli.install()`, and asserts the file uploaded is
ours at `/tmp/.agy-auth.json`. A fork bump that renames the variable or moves
the container path fails there rather than in production.

## Roster and judge registry

- `antigravity-cli` declares no `MODEL_CONNECTION`, so discovery read no
  provider off it and the harness was permanently unselectable. It is annotated
  (`_ANNOTATED_PROVIDERS`) and offered under `OAUTH_SUBSCRIPTION` only
  (`_ANNOTATED_KINDS`) — offering an API key would put a choice in the picker
  that `env_for` refuses at launch.
- Model catalog: `["google/gemini-3-pro", "google/gemini-3-flash"]`. Gemini 3
  because the adapter raises for any `2.5` name combined with a reasoning
  effort; the `google/` prefix because the adapter discards it and `agy` talks
  to Google and nowhere else.
- `JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]` admits `agy` beside `codex` and
  `claude-code` (run-104's finding). Asserted as a subset of the pinned
  rewardkit's live `known_agents()` rather than as a literal, so a rebase that
  drops the agy patch fails at test time instead of at grading time. Migration
  `125b1c2d3e4f` widens `ck_job_env_exact_selector` to match, because Alembic
  does not diff CHECK expressions and widening only the application half leaves
  the database refusing a pair the API accepts.
- No `REWARDKIT_MODEL` for `agy`: its backend reads `AGY_MODEL_EFFORT`, and no
  value of either has been exercised through the pinned transport test.
- Web: the provider wire schema is a zod enum, so an `antigravity` credential
  coming back from the API would have failed to parse in the browser. The
  per-provider kind rule moved from an inline `provider !== "openrouter"` into
  a table, which stopped being the rule the moment a second single-kind
  provider existed.

## The credential the principal named is the wrong file

He named `/Users/djb/.gemini/oauth_creds.json`. That is a Google OAuth file in
the right directory tree owned by the **wrong Harbor agent**: `gemini_cli.py`
reads it via `GEMINI_OAUTH_CREDS_PATH` / `GEMINI_FORCE_OAUTH` and it drives the
`gemini-cli` harness. `antigravity-cli` reads
`~/.gemini/antigravity-cli/antigravity-oauth-token` via `AGY_AUTH_JSON_PATH` /
`AGY_FORCE_AUTH_JSON`.

Measured two ways sharing no code, and the file's contents were never read,
printed, copied into this repo, or put in any fixture:

1. **Live probe.** A copy staged at `agy`'s expected path under an isolated
   `HOME`; `agy --print` printed an `accounts.google.com` sign-in URL, waited
   60s, exited `status=ERROR`. The staged copy was destroyed immediately.
2. **Scope check.** `agy` signs in as OAuth client
   `1071006060591-tmhssin2h21lcre235vtolojh4g403ep` against
   `https://antigravity.google/oauth-callback`, requesting three
   Antigravity-specific scopes (`aicode`, `cclog`, `experimentsandconfigs`). A
   boolean-only inspection — key presence and substring tests, no values —
   confirms `oauth_creds.json` carries none of them.

Different OAuth client, different scopes. Not convertible.

**No structural change was needed**, which is the useful part: the wiring built
in Phase 3 already carries the blob as `AGY_AUTH_JSON`, materialises it 0600,
and sets `AGY_AUTH_JSON_PATH`. Only the *file* the principal supplies changes.

What the reconciliation did add is a guard, because this mistake fails
silently. The adapter uploads whatever the path names, verbatim, with no
conversion and no validation, and `agy` responds to a wrong credential by
blocking on interactive sign-in — inside a trial container that is a burned
timeout and a generic failure with nothing naming the credential.
`reject_wrong_antigravity_token` refuses at *registration*, the one moment a
person is present to read why, with a 422 naming both the file they reached for
and the command that mints the right one. It is a necessary condition and
deliberately not a sufficient one: anything unparseable or lacking a scope
field passes, because we hold no specimen of a valid `agy` token and refusing
what we cannot judge would reject valid credentials to catch invalid ones.

Also worth recording: this machine has no `antigravity-oauth-token` on disk
despite `agy` being signed in here. That is the desktop-keyring case, and it is
why the containerised login helper exists rather than a file copy.

## Rotation

The container copy rotates and is destroyed every run — `agy` rewrites the
token with a refreshed access token, and `run()`'s `finally` removes it. The
vaulted copy is never written back, so what the platform holds stays as minted,
and it stays valid as long as its *refresh* token does. An expired access token
inside it is harmless.

Whether Google rotates the refresh token itself for `agy`'s client is **not
verified** and cannot be without a real token and two runs a day apart;
Google's installed-app clients documentedly do not rotate per use. The risk
worth planning for is the six-month inactivity expiry: a vaulted token nobody
runs dies silently. The vault already has `expires_at` →
`CredentialHealth.EXPIRING_SOON` to surface that, but nothing can populate it
without a specimen. Recommended once the first real token exists: read its
expiry field at registration so the settings page warns before a run dies.

## What the principal must produce

**One plaintext OAuth token file per Gemini account.** Not a key, not a project
id, not a service-account JSON — those do not exist for `agy`.

On a machine with Docker and a browser, once per account:

```
uv run python -m harbor.agents.installed.antigravity_login \
  --output ~/agy-tokens/<account-label>.token
```

The helper runs `agy`'s Google sign-in inside a throwaway `python:3.11-slim`
container, which has no OS keyring, so `agy` falls back to writing the token in
plaintext and the helper copies it out. On a desktop `agy` stores it in the
keyring in an opaque format that cannot be extracted, which is why the
container detour exists. It prints the `accounts.google.com` URL to open.

Each file's whole contents is the credential: paste it into the vault as
provider `antigravity`, kind `oauth_subscription`. `agy` refreshes access
tokens off it headlessly forever after, so this is once per account, not per
run.

## Verification

Every command with `set -o pipefail`. Focused suites only — `make check` is the
controller's, at push time.

```
uv run pytest services/api/tests/test_bundles.py -q -k harbor_conformance
  4 passed, 29 deselected

uv run pytest packages/ge-core/tests cli/tests \
  services/api/tests/test_agents_roster.py services/api/tests/test_bundles.py \
  services/api/tests/test_cli_credentials.py services/api/tests/test_credentials.py \
  services/api/tests/test_migrations.py services/api/tests/test_jobs_api.py -q
  824 passed, 5 deselected

uv run pytest packages/ge-adapter-apex/tests/test_verifier_environment.py \
  services/api/tests/test_draft_gate_api.py services/api/tests/test_new_task_authoring.py \
  services/api/tests/test_openrouter_models.py services/api/tests/test_startup.py \
  services/api/tests/test_task_workspace.py services/worker/tests -q
  708 passed, 2 skipped, 1 deselected

uv run pytest packages/ge-criteria/tests -q                          269 passed
uv run pytest services/api/tests/test_authoring*.py -q                76 passed

uv run ruff check packages/ services/ cli/                           All checks passed!
uv run ruff format --check packages/ services/ cli/                  320 files already formatted
uv run mypy packages/ge-core/src services/api/src cli/src            no issues, 137 files

cd web && pnpm type-check                                            clean
cd web && pnpm lint                                                  clean
cd web && pnpm test                                                  699 passed (40 files)

make contracts                                                       exit 0
cd services/api && uv run alembic heads                              125b1c2d3e4f (head)
```

Test database `ge_test_wireagy`, dropped and recreated before the runs that
touch migrations.

## Not done, and why

- **No live `agy` *task* run.** The only live `agy` execution was the auth
  probe above, which proved the credential negative. Rule 7 of the standing
  intuitions applies to the rest: a green run that stubbed the expensive half certifies
  something nobody checked. Everything above is measured against the real
  installed fork; nothing is measured against a real Google sign-in. The first
  thing to do with the principal's first token file is one end-to-end trial.
- **Migrations chain onto `116b1c2d3e4f`**, the current head, matching what the
  116 migrations did. Rule 3 says the pre-wave head with the integrator
  rebasing; chaining there would have made two heads locally and broken
  `test_exactly_one_alembic_head` for this branch. Two revisions to rebase if
  another agent lands one first: `125a1b2c3d4e` then `125b1c2d3e4f`.
- **No independent review pass.** The task explicitly forbade subagents, Devin,
  and codex. Rule 6 in this worktree's CLAUDE.md wants one; it needs to happen
  before merge.
- **Credential import does not discover an agy token.** `ge credentials import`
  sweeps `~/.claude` and `~/.codex`; adding
  `~/.gemini/antigravity-cli/antigravity-oauth-token` would be a convenience,
  but the principal's several accounts will live in custom paths, so a default
  sweep would pick an arbitrary one.
- **The rewardkit judge backend refuses MCP** (`NotImplementedError`, the
  argument shape for `agy mcp add` is unverified upstream) and this change does
  not fix that.
- **`PATCHES.md` and `harbor-sync`** — the rest of ticket 125 — are untouched.
  This is the pin half only.
