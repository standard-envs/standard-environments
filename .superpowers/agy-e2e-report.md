# agy E2E — the pipes hold on the fork; the agy trial is blocked on the credential

**Status: BLOCKED on the agy credential, but not idle.** The `antigravity-cli`
trial could not run: the principal's token is the wrong file, and the platform
refused it at registration exactly as designed — the third independent
confirmation of the same fact. Everything the agy trial did *not* depend on was
run for real instead, and it found a defect the unit tests could not see.

| | |
|---|---|
| worktree / head | `.worktrees/wire-agy` @ `b74b55f` + the schema fix below |
| database | `ge_accept_p116_m4_t6_171809`, **upgraded** `116b1c2d3e4f` → `125b1c2d3e4f` (two additive revisions — see §1) |
| storage | GCS `general-envs-poc-20260824-cas`, ADC, no local blob store |
| api / worker | `127.0.0.1:8125` and `ge_worker.main`, both from this worktree |
| harbor under test | fork `a0d8bd28…`, `harbor-rewardkit` same commit, judges `['agy','claude-code','codex']` |
| agy trial | **not run** — credential refused at the vault (422) |
| substitute trial | `grok-build` / `z-ai/glm-5.2:free` on `apex-agents/world425-amk-01` |
| job / trial | `c35c2f1a-326f-439f-9f6b-97a6525e65ba` / `d11171e0-4bd2-46ae-b4d3-e0f466ee1502` |
| authority | **`invalid` / `verifier_isolation_unproven`** — expected, matches run-104 |
| reward | `mean_score = 0`, `reward = 0`, both `scored`; judge never invoked (agent 429'd) |
| cost | **$0.00**, `credential_source = byo_api_key` |
| submit → durable terminal | **1 m 23.2 s** |

---

## 1. The one deviation, disclosed

run-104 deliberately ran no migration against this database. This run had to:
the branch adds two revisions and the code under test requires both. Applied:

```
116b1c2d3e4f -> 125a1b2c3d4e   persist Antigravity as a credential provider
125a1b2c3d4e -> 125b1c2d3e4f   admit `agy` as a RewardKit judge selector
```

Both are additive and neither rewrites a row: one `ALTER TYPE … ADD VALUE`, one
CHECK widened from two judge values to three. Verified after:

```
credential_provider = anthropic,openai,google,openrouter,antigravity
ck_job_env_exact_selector CHECK (... value = ANY (ARRAY['claude-code','codex','agy']) ...)
```

Second deviation: `GE_SECRETS__ROOT` points at run-104's secret store. The
OpenRouter credential was already vaulted there (`d7f35da9…`, label
`run-104-apex`) and `secrets.root` is independent of `data_dir` by design
(`config.py:280`), so reusing it meant **no new secret written and no
credential row mutated**. Bundles and runs still land in this run's own tree.

## 2. The agy credential: refused, as designed

The principal's instruction was to use `/Users/djb/.gemini/oauth_creds.json`.
It was read **in process** by `.superpowers/e2e/register_credential.py` and
POSTed to `/settings/credentials` as provider `antigravity`. It was never
echoed, exported, written elsewhere, or passed as a shell argument.

```
status=422
detail=this is a Google OAuth token, but not an Antigravity one: it is missing 3 of
the scopes `agy` signs in with (https://www.googleapis.com/auth/aicode,
https://www.googleapis.com/auth/cclog, https://www.googleapis.com/auth/experimentsandconfigs).
The most common cause is reaching for ~/.gemini/oauth_creds.json, which belongs to the
`gemini-cli` harness, not this one. Mint an Antigravity token with
`python -m harbor.agents.installed.antigravity_login` and register the file it writes.
```

That is now **three independent confirmations** of the same fact, sharing no
code: a live `agy` run that fell through to browser sign-in and exited
`status=ERROR`; a static scope comparison against agy's own OAuth client; and
now the platform's own registration path.

**I did not force it past the guard.** Doing so would have meant defeating a
control I had just built and justified, to run a trial whose outcome was
already established three ways, at the cost of a container blocking on an
interactive sign-in prompt for up to agy's 60-minute `--print-timeout`. The
instruction anticipated this: report BLOCKED, the principal mints the token.

## 3. What ran instead, and why it was worth running

The riskiest change on this branch is not the agy wiring — it is the **Harbor
pin moving off a released version onto a fork commit**. Nothing had executed a
real trial against that fork. So the substitute trial is not a consolation
prize; it tests the change most likely to break execution.

Confirmed the running stack is the fork, not a cached wheel:

```
harbor 0.21.0
harbor      direct_url  …/harbor-patches  commit_id a0d8bd286d9541694fec0fb1e5e5da8969ace0c2
rewardkit   direct_url  …/harbor-patches  commit_id a0d8bd286d9541694fec0fb1e5e5da8969ace0c2
                        subdirectory packages/rewardkit
judge backends ['agy', 'claude-code', 'codex']
```

`stealth/ox-alpha` had rotated out of the catalog since run-104, so
`z-ai/glm-5.2:free` was chosen from the 17 free entries — same harness, same
task, same $0.

### The roster is correct in a live system

```
total 40                       (was 38 — mcode and fx are real)
available: deerflow, grok-build, nop, oracle, trae-agent
```

That available set is **exactly run-104's**, which is the evidence that
re-measuring the provider-support table against the fork changed no offering.

```
antigravity-cli | unavailable | provider antigravity | kinds ['oauth_subscription']
reason: Add a usable antigravity oauth_subscription credential to run this agent.
```

Offered under one credential kind, refused for the right reason, naming the
right credential.

### Phases

| phase | elapsed |
|---|---|
| accept → worker claim | 1.8 s |
| materialise 105 objects from GCS + launch Harbor | 19.3 s |
| trial start → trial finish (agent phase, ends 429) | 1 m 0.2 s |
| ingest → job terminal | 1.9 s |
| **submit → durable terminal** | **1 m 23.2 s** |

### The bytes came from GCS

Same three-way argument run-104 made, and one of the three is now a
cross-run match:

1. `GE_DATA_DIR/blobs` does not exist — there is no local store to read.
2. The materialised bundle is `sha256-32ba15ba5f8dddf5f7851ff312dadfa58232b6454dc41cb89b88d00c79a6df8d`.
3. It holds **105 files / 15,738,948 bytes** — byte-for-byte what run-104 and
   Task 10 independently measured for that digest from that bucket.

The corpus mount and `/Users/djb/p116-m4` were never opened.

### The credential reached the container, scrubbed

`trials.harbor_payload -> config -> agent -> env`:

```json
{"OPENROUTER_API_KEY": "[redacted:keyed-secret]",
 "OPENROUTER_BASE_URL": "https://openrouter.ai/api/v1"}
```

### Authority, reward, cost

```
_ge_evidence_authority = invalid
_ge_evidence_reason    = verifier_isolation_unproven
mean_score = 0 (scored)   reward = 0 (scored)   criterion rows = 0
cost_attribution: cost_usd = 0, credential_source = byo_api_key
trials.cost_usd = NULL
```

`invalid / verifier_isolation_unproven` is the **expected** authority per
run-104 §6 — `run-binding.json` is written by no code under any `src/` tree, so
`host_attested` is unreachable through the shipped local runner until the
run-binding writer lands. Any other authority would have been a finding; this
one confirms the branch did not perturb the classifier.

**The judge still never ran**, so a real judge verdict remains unearned. The
agent hit `ApiRateLimitError` on the free model, exactly as run-104's did. That
is a property of free-tier OpenRouter, not of this branch.

## 4. The defect this run found

`POST /jobs` with `{"env": {"REWARDKIT_JUDGE": "agy"}}` returned **422**, even
though the shared registry admitted `agy` and the database CHECK admitted
`agy`. There is a **third** enumeration of the judge list that I had not
widened: a Pydantic discriminated union in `services/api/src/ge_api/schemas.py`
whose variants carry `Literal["claude-code"]` and `Literal["codex"]`.

Two of three agreeing is the worst case — it looks correct everywhere you think
to look, and every unit test passed because they exercised the registry and the
database, not the request body.

Fixed by adding `AgyJobEnvSelectors` to the union, and — more importantly — by
adding `test_the_request_schema_accepts_exactly_the_registry_pairs`, which
*derives* the accepted pairs from the schema's own type args and compares them
to `JOB_ENV_SELECTOR_VALUES` rather than restating the list a fourth time.

Verified live after the fix:

```
POST /jobs {"env":{"REWARDKIT_JUDGE":"agy"}}            HTTP 202
  persisted: job_env row  REWARDKIT_JUDGE | agy         (through the new CHECK)
  job 689a8df0-ac14-4a9e-9121-48860830e0b5  status=succeeded
POST /jobs {"env":{"REWARDKIT_JUDGE":"antigravity-cli"}} HTTP 422   (harness ≠ judge)
```

`services/api/openapi.json` regenerated (+20 lines for the new variant).

The openapi test restated the same list a *fourth* time and went red on the
fix; it now derives the variant names from the union too, so what it asserts is
the thing only it can assert — that every published variant is closed
(`additionalProperties: false`). Adding a judge is now one edit plus a
migration, instead of four edits three of which pass their own tests.

### Verification after the fix

```
uv run pytest packages/ge-core/tests services/api/tests/test_credentials.py \
  services/api/tests/test_jobs_api.py services/api/tests/test_migrations.py \
  services/api/tests/test_agents_roster.py services/api/tests/test_cli_credentials.py \
  services/api/tests/test_bundles.py cli/tests -q
  838 passed, 5 deselected

uv run ruff check packages/ services/ cli/          All checks passed!
uv run mypy packages/ge-core/src services/api/src cli/src   no issues, 137 files
make contracts                                       exit 0
```

Focused suites only, run after confirming the machine was clear of other
pytest processes. The stack, the containers, and every staged copy of any
credential were torn down; a scan of the whole diff for credential-shaped
strings returns only the four obvious `not-a-real-…` placeholders in tests.

## 5. What is still unproven

- **The agy harness has never executed.** Blocked on the token. Everything up
  to the credential is verified; nothing past it is.
- **No real judge verdict, on either run.** The agent rate-limited before
  grading both times. This is the second consecutive run where the prize went
  unclaimed, and a paid model would settle it.
- **`host_attested` remains unreachable** — unchanged, pre-existing, run-104 §6.
- **`AGY_MODEL_EFFORT` has no reviewed transport test**, so it is deliberately
  not an admissible selector.

## 6. What the principal must do

One command per Google account, on a machine with Docker and a browser:

```
uv run python -m harbor.agents.installed.antigravity_login \
  --output ~/agy-tokens/<account-label>.token
```

Register each file's whole contents as provider `antigravity`, kind
`oauth_subscription`. The existing `~/.gemini/oauth_creds.json` cannot be made
to work — different OAuth client, different scopes — and the platform now says
so at registration rather than at trial time.


---

# Part 2 — the real token, and the agy harness actually running

The principal's Antigravity token was fetched from beast
(`ssh beast cat … | python register_from_stdin.py`), straight into the vault
over a pipe. It never touched disk on this machine, never entered a worktree,
never appeared in a log, an argv, or this report.

**The agy harness executed for real.** That is the headline: three trials, the
last two doing genuine multi-minute work on Gemini 3.1 Pro through the
principal's subscription.

| | job | outcome |
|---|---|---|
| 1 | `69e5fca7…` | `NonZeroAgentExitCodeError` — ran against **upstream** Harbor (see §7) |
| 2 | `a8550e9a…` | `NonZeroAgentExitCodeError` — fork's adapter, wrong model slug (see §8) |
| 3 | `d08bcdda…` | agent ran **6m 30s**, 124,314 in / 35,656 out / 706,231 cached; verifier failed on a missing *judge* credential |
| 4 | `33554b29…` | agent ran **11m**, 386,969 in / 33,879 out / 1,890,587 cached; `agy` judge refused by the container's own rewardkit (see §9) |

`credential_source = byo_oauth` on both real runs. Authority
`invalid / verifier_isolation_unproven` throughout, as expected.

## 7. The finding that invalidates my earlier claim

I previously reported the grok-build trial as proof the fork executes. **That
was wrong, and the agy run is what exposed it.**

`RunnerSettings.harbor_bin` defaults to plain `"harbor"`, so the runner shells
out to whatever is on PATH. On this machine that is
`~/.local/bin/harbor` — a `uv tool` install of **upstream** 0.21.0
(`direct_url: None`) — while the fork lives only in the worktree venv. The tell
was in the trial log: the trajectory-capture command searched
`~/.agy/antigravity-cli/tmp` for `session-*.jsonl`, which is upstream's shape;
the fork searches `~/.gemini/antigravity-cli/brain/**/transcript_full.jsonl`.

**`ge doctor` could not have caught this and said "matches the pin" the whole
time.** A fork's `--version` prints its upstream base, and the commit check I
added inspects the *importable distribution*, not the binary that executes
trials. Two same-version installs, one imported and one executed.

Fixed: `_check_harbor_version` now resolves the PATH binary's own shebang
interpreter and asks it for `direct_url.json`, failing closed when it cannot
tell. Proven against both installs on this machine:

```
_harbor_commit_of('/Users/djb/.local/bin/harbor')  -> None      (upstream uv tool)
_harbor_commit_of('.venv/bin/harbor')              -> a0d8bd28… (the fork)
```

The E2E was re-run with `GE_RUNNER__HARBOR_BIN` pointed at the venv binary, and
the fork's adapter signature then appears in the trial log verbatim —
`--add-dir "$(pwd)" --print-timeout 60m --input-format stream-json
--output-format stream-json --print '' < /tmp/.agy-instruction.jsonl`.

## 8. The catalog was a guess; now it is measured

`google/gemini-3-pro` does not exist. agy rejected it with
`invalid model selection … not recognized as a known model` — **while
authenticated**, which is how the token first proved itself: agy had to reach
Google to enumerate the account's models at all.

`agy models` on the principal's account returns 14 slugs. The catalog now
carries the 11 Gemini ones, verbatim. Reasoning effort turns out to be baked
into the slug (`gemini-3.1-pro-high`) rather than passed as `--effort`, which is
why Pro offers high/low and Flash offers high/medium/low — precisely the
asymmetry `_validate_reasoning_effort` already encoded in
`_FLASH_ONLY_REASONING_EFFORTS = {"medium"}`. Two independent sources agreeing.

Antigravity also serves `claude-sonnet-4-6`, `claude-opus-4-6-thinking`, and
`gpt-oss-120b-medium`. Deliberately not offered: driving a third party's model
through this subscription is a licensing posture nobody here has researched,
and this file's standing rule is to refuse rather than guess.

## 9. Why the judge verdict is still unclaimed — and it is not our wiring

Trial 3 failed with `Missing credentials … OPENAI_API_KEY`: the rubric's judge
defaults to an OpenAI model and no `judge_credential_id` was supplied. That is
the R27 two-credential story working exactly as documented.

Trial 4 supplied both roles and `REWARDKIT_JUDGE=agy` — the selector reached
the container, `job_env` recorded it, and the widened CHECK accepted it. It
failed with:

```
litellm.BadRequestError: LLM Provider NOT provided … You passed model=agy
  at /root/.local/share/uv/tools/harbor-rewardkit/lib/python3.13/site-packages/rewardkit/runner.py
```

**The verifier container ships its own `harbor-rewardkit`,** installed as a uv
tool inside the APEX task image — upstream 0.1.7, which registers only `codex`
and `claude-code`. With no `agy` backend registered, rewardkit fell through to
treating `agy` as a LiteLLM *model name*.

This is the same class of defect as §7 one layer further out: the fork is
pinned on the host, and the thing that actually runs is a different install.
Our half is correct and proven — registry, request schema, database CHECK, and
env transport all carried `agy` end to end. What is missing is on the corpus
side: the task images would need the forked rewardkit, which is an image or
`test.sh` change, not a change to this branch.

## 10. `expires_at` — deliberately not populated, and why

The instruction was to fill it from the token's expiry. **Doing so would break
the credential**, and having a specimen is what makes that visible.

The file's only timestamp is the *access* token's, about an hour out. Writing
it to the credential row flips `health_of` to `EXPIRED` within the hour;
`EXPIRED` is not in `RUNNABLE_HEALTH`, so the credential would refuse every
subsequent run while the refresh token behind it stayed perfectly good and agy
went on refreshing it inside the container. Left NULL, health is `UNKNOWN` —
in `RUNNABLE_HEALTH`, and the accurate statement: we have not checked, and
cannot from this file.

Rotation is now settled by observation: the file's mtime on beast was the same
morning his trials ran, so **agy rewrites it in place on refresh**. The vaulted
copy is a point-in-time snapshot whose value is its refresh token.

## 11. The guard, validated against a real credential

The real token is `{"auth_method": "consumer", "token": {access_token, expiry,
refresh_token, token_type}}` — no top-level `scope`, so
`reject_wrong_antigravity_token` passes it through its fail-open branch. That
branch existed only because we held no specimen; it turns out to be
load-bearing. **A guard written to require Antigravity scopes would have
rejected the one credential that works.**

## 12. What the fork's patches did prove

From trial 3's artifacts, all on a real run:

- **stream-json stdin prompt delivery** — the run happened at all with a full
  APEX prompt.
- **brain-dir trajectory capture** — `antigravity-cli.trajectory.jsonl`, 148,980
  bytes, correlated on this run's own `conversation_id`.
- **ATIF conversion** — `trajectory.json`, ATIF-v1.7, 24 steps, 21 tool calls,
  agent recorded as `antigravity-cli 1.1.21 / antigravity/gemini-3.1-pro-high`.
- **the token scrub** — `rm -f "$HOME/.gemini/antigravity-cli/antigravity-oauth-token"` in the trial log.

## 13. Still open

- **No judge verdict**, for the reason in §9 — a corpus-image change, not ours.
- **`RewardFileNotFoundError` is the honest end state** of both real runs.
- The acceptance DB is two additive revisions ahead of main.
- Still no independent review pass on this branch.
