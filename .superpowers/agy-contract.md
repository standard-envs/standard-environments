# The `agy` contract, as measured from the patched Harbor

Read-only Phase 1 output. Everything below was read out of
`https://github.com/davidbzyk/harbor-patches` at
`a0d8bd286d9541694fec0fb1e5e5da8969ace0c2` (head of
`fix/antigravity-adapter-and-agy-judge`), not inferred.

## What the fork actually is

`harbor-patches` is a fork of Harbor whose `main` sits at upstream `f03db62f`
and still declares `version = "0.21.0"` in `pyproject.toml`. The agy branch is
**five commits ahead of that main**, and they touch exactly ten files:

```
packages/rewardkit/src/rewardkit/agents.py          +211   the agy judge backend
packages/rewardkit/src/rewardkit/judges.py            +1   thread cwd into build_command
packages/rewardkit/src/rewardkit/models.py           +24   criterion-name collision fix
packages/rewardkit/src/rewardkit/reward.py           +72   criterion-name disambiguation
src/harbor/agents/installed/antigravity_cli.py      ~952   the adapter, largely rewritten
+ 5 test files
```

Two facts that matter for the pin switch:

1. `antigravity-cli` is **already a first-class upstream agent** —
   `AgentName.ANTIGRAVITY_CLI = "antigravity-cli"`,
   `harbor.agents.factory` maps it to
   `harbor.agents.installed.antigravity_cli:AntigravityCli`. The patch rewrites
   that adapter; it does not introduce it. So nothing in the platform needs a
   new agent *name* — the roster already carries `antigravity-cli`.
2. The fork is `0.21.0` with five commits on top, so digest conformance is
   testing the same tree the current pin tests plus these five diffs, none of
   which touch `harbor/tasks` or the digest algorithm. (Verified by the file
   list above: the diff is confined to one agent adapter and rewardkit.)

## Authentication — headless, but it needs a one-time human step

**Not blocked.** There is a real headless path. It is a *token file*, not an
env-var secret, and that distinction is the whole integration problem.

`agy` has no API key and no service-account path. `antigravity_cli.py:216-231`
states it plainly: interactive browser OAuth is the only way to *mint* a
credential. But once a token file exists, agy refreshes access tokens off it
headlessly, with no keyring — so the credential is provisioned once, out of
band, and every run after that is non-interactive.

### The wrong file, and why it is the easy mistake

**`~/.gemini/oauth_creds.json` is not this credential.** It is a Google OAuth
file, in the same directory tree, owned by a *different* Harbor agent:
`gemini_cli.py:715-743` reads it via `GEMINI_OAUTH_CREDS_PATH` /
`GEMINI_FORCE_OAUTH` and uploads it to `~/.gemini/oauth_creds.json` in the
container. That drives the **`gemini-cli`** harness. `antigravity-cli` reads a
different file at a different path through different variables.

Measured twice, by two methods sharing no code:

1. **Live.** Staged a copy of `oauth_creds.json` at
   `$HOME/.gemini/antigravity-cli/antigravity-oauth-token` in an isolated
   `HOME` and ran `agy --print`. It did not authenticate — it printed an
   `accounts.google.com` sign-in URL, waited 60s, and exited with
   `status=ERROR`. The staged copy was destroyed immediately afterward.
2. **Static.** `agy`'s own sign-in URL names OAuth client
   `1071006060591-tmhssin2h21lcre235vtolojh4g403ep`, redirect URI
   `https://antigravity.google/oauth-callback`, and a scope set including
   three Antigravity-specific scopes: `.../auth/aicode`, `.../auth/cclog`,
   `.../auth/experimentsandconfigs`. A boolean-only inspection of
   `oauth_creds.json` (no values read or printed) confirms it carries **none**
   of the three. It is a different OAuth client with a different scope set, so
   no amount of copying makes one into the other.

**The failure mode is why this is worth a guard.** Harbor's adapter uploads
whatever `AGY_AUTH_JSON_PATH` names, verbatim, with no conversion and no
validation. Hand it the wrong Google credential and `agy` does not error — it
falls through to interactive sign-in and blocks. Inside a trial container
nobody can sign in, so the run burns its timeout and returns a generic failure
with nothing pointing at the credential. That is the "judge cannot read the
evidence" class of bug: expensive, and silent.

Note also that this machine has **no** `antigravity-oauth-token` on disk even
though `agy` is signed in here (`~/.gemini/antigravity-cli/` holds `brain/`,
`conversations/`, `jetski_state.pbtxt`). That is the desktop keyring case the
adapter docstring describes, and it is exactly why the login helper exists.

### Minting the token (the human step)

`src/harbor/agents/installed/antigravity_login.py` exists for exactly this:

```
uv run python -m harbor.agents.installed.antigravity_login
```

It runs agy's Google sign-in inside a throwaway `python:3.11-slim` Docker
container. The container has no OS keyring, so agy falls back to writing a
**plaintext** token file at `/root/.gemini/antigravity-cli/antigravity-oauth-token`,
which the helper copies to the host (default
`~/.gemini/antigravity-cli/antigravity-oauth-token`). It scrapes the
`https://accounts.google.com/o/oauth2/auth?...` URL out of the agy TUI pane for
the operator to open. This sidesteps the desktop case where agy stores the
token in the OS keyring in an opaque format that cannot be extracted.

One token file per Google account. The principal has several accounts ready, so
this is N runs of the helper writing N files.

### Consuming the token (the headless path)

`AntigravityCli._resolve_auth_token_path` (`antigravity_cli.py:183-214`), read
during `install()`:

| Variable | Read via | Meaning |
|---|---|---|
| `AGY_AUTH_JSON_PATH` | `self._get_env` | path to the token file **on the Harbor host**; raises if not a file |
| `AGY_FORCE_AUTH_JSON` | `self._get_env` (`parse_bool_env_value`) | use the host default `~/.gemini/antigravity-cli/antigravity-oauth-token` |
| neither set | — | returns `None`: no seeding, run falls back to interactive sign-in and hangs |

`_seed_oauth_token` then `environment.upload_file`s it to the container staging
path `/tmp/.agy-auth.json`, `chown`s it to the agent user, moves it to
`$HOME/.gemini/antigravity-cli/antigravity-oauth-token`, and `chmod 600`s it.
`upload_file` is used deliberately so the credential never lands in Harbor's
command logs. `run()`'s `finally` block `rm -f`s it again, because agy rewrites
that file with a refreshed token mid-run and it would otherwise persist in a
retained container (`delete=False`).

**The integration consequence:** both variables are read through
`BaseAgent._get_env`, whose sources are `(self._extra_env, os.environ)` — and
our credential channel populates `extra_env` (`ge_core.harbor_process` →
`AgentFactory`). So the env *plumbing* is reachable. But the value is a
**host filesystem path**, so the platform has to materialise the token to a
file on the runner and point `AGY_AUTH_JSON_PATH` at it. That is exactly the
shape `CredentialProvider.OPENAI / OAUTH_SUBSCRIPTION` already has:
`CODEX_AUTH_JSON` carries the blob, and the runner writes the file and sets
`CODEX_AUTH_JSON_PATH` (see `credential.py`'s OpenAI-OAuth branch and its note
about `CODEX_AUTH_JSON_PATH` being in `unset` precisely because an inherited
value would win). `AGY_AUTH_JSON` / `AGY_AUTH_JSON_PATH` is the same pattern
with the same hazard, and the judge-backend docstring
(`rewardkit/agents.py:349-354`) names `CODEX_AUTH_JSON`'s convention as the
model to copy.

`AGY_FORCE_AUTH_JSON` is the hazardous twin: a truthy inherited value makes a
run silently authenticate on the *operator's* token. It belongs in `unset`.

## What the adapter injects into the container

From `AntigravityCli.run()` (`antigravity_cli.py:768-928`):

**Env passed to every `exec_as_agent`:**
- `GEMINI_CLI_TRUST_WORKSPACE=true` — hardcoded; without it the CLI refuses to
  honour `--yolo` in an untrusted workspace and reverts approval mode.
- Passed through from the **host `os.environ`** if present (note: `os.environ`,
  not `_get_env` — `extra_env` does *not* reach these):
  `GEMINI_API_KEY`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT`,
  `GOOGLE_CLOUD_LOCATION`, `GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_API_KEY`.
  None of these actually authenticate agy (it has no API-key path); they are
  inherited for the underlying Gemini plumbing.

**The command:**

```
$HOME/.local/bin/agy --dangerously-skip-permissions --add-dir "$(pwd)" \
  --model <model> [--effort <low|medium|high>] [--sandbox] --print-timeout <dur> \
  --input-format stream-json --output-format stream-json --print '' \
  < /tmp/.agy-instruction.jsonl 2>&1 | stdbuf -oL tee /logs/agent/antigravity-cli.txt
```

Each piece is load-bearing and documented in the source:

- `--add-dir "$(pwd)"` — agy ignores the process cwd and defaults its workspace
  to `~/.gemini/antigravity-cli/scratch`. Without this, "create hello.txt"
  lands in agy's scratch dir and every file-checking verifier fails.
- **stdin stream-json instead of argv** — `--print`/`--prompt` takes the prompt
  as a single argv value, which blows past `ARG_MAX` on long-context tasks
  (observed failing at ~437KB with "Argument list too long"). agy has no plain
  stdin mode, so the instruction is uploaded as one NDJSON line
  `{"event":"user","message":{"content": ...}}` to `/tmp/.agy-instruction.jsonl`
  and redirected in. `--print ''` still has to be present to satisfy the flag
  parser; its content is ignored. The file is scrubbed in `finally`.
- `--print-timeout` — `CliFlag` with `default="60m"`,
  `env_fallback="AGY_PRINT_TIMEOUT"`, so it honours `--ae`/`--ak`. Validated
  eagerly at construction against Go duration syntax
  (`^(\d+(\.\d+)?(ns|us|µs|ms|s|m|h))+$`). agy's own default is 5m, which aborts
  long tool turns with "timeout waiting for response".
- `--sandbox` — the other `CliFlag`, a bool.

**Also written before the run:**
- Skills → `~/.gemini/config/skills/` (the old `~/.agy/antigravity-cli/skills/`
  was never read).
- MCP → `~/.gemini/config/mcp_config.json`, schema
  `{"mcpServers": {name: {command,args,disabled}}}` for stdio,
  `{name: {serverUrl,disabled}}` for http. Harbor's `sse` and `streamable-http`
  both collapse onto agy's single http type.
- A legacy `~/.agy/antigravity-cli/settings.json` model-alias block, which the
  source itself says a live probe proved agy never reads. Kept harmlessly.

**After the run:** the trajectory is recovered from
`~/.gemini/antigravity-cli/brain/<session>/.system_generated/logs/transcript_full.jsonl`,
correlating on the `conversation_id` from the stream-json result event, and
converted to ATIF v1.7 (`SUPPORTS_ATIF = True`). Usage totals are parsed from
the tee'd stream-json `result` event and costed through LiteLLM pricing —
`None` on a pricing miss rather than a misleading `$0`.

## Model routing

`run()` enforces `provider/model_name` and then **discards the provider**:

```python
if not self.model_name or "/" not in self.model_name:
    raise ValueError("Model name must be in the format provider/model_name")
model = self.model_name.split("/")[-1]
```

So there is **no provider gate** — any prefix is accepted and thrown away, and
`--model` gets the bare tail. The real routing constraints are on
`reasoning_effort`, validated at construction
(`_validate_reasoning_effort`, `antigravity_cli.py:128-156`):

- valid values are exactly `low` / `medium` / `high` — agy rejects `minimal`
  at arg-parse time, unlike the broader Gemini thinking-level vocabulary;
- any `2.5` in the model name + a `reasoning_effort` → raises ("Gemini 2.5
  models do not support reasoning_effort. Use a Gemini 3 model");
- `medium` is **flash-only**: `medium` + a name without `flash` → raises.

Which means the model routes are Gemini 3 family, and the effort axis splits
pro (`low`/`high`) from flash (`low`/`medium`/`high`).

## The rewardkit judge backend

`rewardkit.agents.AntigravityCLI`, `name = "agy"`, `cli_name = "agy"`,
registered alongside `claude-code` and `codex` via `register_agent`. So
`get_agent("agy")` / `known_agents()` include it in the fork and not upstream.

- **Install:** `curl -fsSL https://antigravity.google/cli/install.sh | bash`.
- **Auth:** `ensure_installed()` is deliberately **not** overridden — there is
  no `agy login` subcommand to drive headlessly, so credential provisioning is
  the caller's job, exactly like `ClaudeCodeCLI`. The token must already sit at
  `~/.gemini/antigravity-cli/antigravity-oauth-token` in the grading container.
  The docstring names `test.sh` in the calling bundle as the right seeding
  point, from `AGY_AUTH_JSON` (raw content) or `AGY_AUTH_JSON_PATH` (in-container
  path). rewardkit has no `upload_file` channel of its own.
- **Command:** `agy --dangerously-skip-permissions [--add-dir <abspath(cwd)>]
  --output-format json --json-schema <tmpfile> [--effort <e>] --print <prompt+suffix>`.
- **`--add-dir` is absolute and mandatory-when-known.** A live probe on
  2026-08-25 proved `--add-dir "."` does *not* resolve against the OS cwd: agy
  searched its own app-data dir and `~` first and only found the marker file by
  shelling out `find /`, which worked solely because
  `--dangerously-skip-permissions` gave it free shell. In a locked-down grading
  container that becomes a judge that cannot read the evidence and returns a
  plausible ungrounded score — the worst judge failure mode, because nothing
  errors. This is why `judges.py` now threads `cwd` into `build_command`.
- **`AGY_MODEL_EFFORT`** is the only env var this backend reads. Optional;
  validated against `{low, medium, high}` and raises rather than passing an
  invalid value into the subprocess. Never guessed, because `--effort` is
  required for effort-tiered models and unsupported for others and that cannot
  be inferred from a model name.
- **Output:** `--output-format json` wraps the answer in
  `{conversation_id, status, response, duration_seconds, num_turns,
  structured_output, json_schema, usage}`. `parse_output` raises on
  `status != SUCCESS` and otherwise unwraps `structured_output` — the same
  envelope key `ClaudeCodeCLI` unwraps, coincidentally identical shape.
- **MCP is unsupported and says so:** `_mcp_add_args` raises
  `NotImplementedError` rather than guessing `agy mcp add`'s argument shape.
- A `_REPLY_DISCIPLINE_SUFFIX` is appended to every prompt because live
  analyze-work found agy models sometimes save artifact-style answers to their
  own scratch dir instead of replying inline.

## The real token's shape (measured, 2026-08-26)

A live specimen from the principal's machine, inspected by key name only —
values were never read, printed, or copied:

```
{"auth_method": "consumer",
 "token": {"access_token", "expiry", "refresh_token", "token_type"}}
```

Two things follow, and both matter.

**It is structurally nothing like `oauth_creds.json`.** That file is a *flat*
Google OAuth document with a top-level `scope`. This one nests the OAuth
bundle under `token` and carries `auth_method` beside it. Structure alone
settles what the scope comparison and the live probe had already settled three
ways over.

**It has no top-level `scope`, so `reject_wrong_antigravity_token` passes it
through** — the fail-open branch, exercised against a real credential for the
first time. That branch existed because we held no specimen; it turns out to be
load-bearing rather than defensive, because the correct token genuinely has no
scope field to check. Had the guard been written to *require* Antigravity
scopes, it would have rejected the only credential that works.

## Rotation

Three facts, and one open question stated as open.

1. **The container copy rotates and is destroyed every run.** `agy` rewrites
   the token file with a refreshed access token during the run, and `run()`'s
   `finally` block `rm -f`s it so nothing survives in a retained container.
2. **The vaulted copy is never written back.** There is no path from the
   container to the vault, so what the platform holds stays as minted. That is
   the right design — a rotating secret written back from inside a trial
   container would be a trial container writing to the vault.
3. **Which means the vaulted copy stays valid as long as its *refresh* token
   does.** The access token inside it being long expired is harmless; `agy`
   refreshes off the refresh token on use.

**Confirmed: agy rewrites the file in place.** The specimen's mtime on the
principal's machine was the same morning his trials ran, and the `expiry` field
inside it was ~45 minutes in the future. So the on-disk file tracks the current
*access* token and is rewritten on every refresh.

**Which is exactly why `expires_at` must not be populated from it.** The only
timestamp in the file is the access token's, about an hour out. Writing that to
the credential row would flip `health_of` to `EXPIRED` within the hour, and
`EXPIRED` is not in `RUNNABLE_HEALTH` — so the credential would become unusable
and refuse every subsequent run, while the refresh token behind it stayed
perfectly good and `agy` went on refreshing it inside the container. The
earlier recommendation to "read its expiry field" was made without a specimen;
with one in hand the honest answer is that this file contains no expiry for the
thing the vault is storing. Leaving `expires_at` NULL yields
`CredentialHealth.UNKNOWN`, which is in `RUNNABLE_HEALTH` and is the accurate
statement: we have not checked, and cannot from this file.

The open question is whether Google rotates the refresh token itself for this
OAuth client. Google's installed-app clients documentedly do not rotate per
use, but that has **not** been verified for `agy`'s client and cannot be
without a real token and two runs a day apart. What is documented to kill a
Google refresh token is worth planning for regardless: six months of
inactivity, user revocation, and exceeding the per-client/per-account token
cap.

**The practical risk is the six-month clock, not per-use rotation.** A token
that sits in the vault unused expires silently. The vault already has the
mechanism to surface that — `expires_at` on the credential row, which drives
`CredentialHealth.EXPIRING_SOON` — but nothing can populate it from an
Antigravity token without a specimen to learn the field from. Recommended once
the first real token exists: read its expiry field and set `expires_at` at
registration, so the settings page warns before a run dies rather than after.

## What the principal must produce

Not a secret string — **one plaintext OAuth token file per Gemini account**,
minted by running, on a machine with Docker and a browser:

```
uv run python -m harbor.agents.installed.antigravity_login \
  --output ~/agy-tokens/<account-label>.token
```

Each file is the entire credential. Nothing else (no API key, no project id, no
service account JSON) is needed or usable.
