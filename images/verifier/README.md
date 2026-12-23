# The platform verifier image

`ge-verifier` — rewardkit + ge-criteria + every grading dependency, preinstalled
(SPEC D13 / §5.2a).

Rewardkit's documented default is `uvx --with harbor-rewardkit rewardkit /tests`,
which resolves and installs at grading time. At our dependency weight that is
slow, and it makes a grade depend on PyPI being up and unchanged — plus it
forecloses `network_mode = "no-network"` entirely. Everything is baked in here
instead.

## Build

```bash
uv run python scripts/build_verifier_image.py            # builds ge-verifier:0.4.8
uv run python scripts/build_verifier_image.py --print    # resolve only, build nothing
```

A bare `docker build` no longer works, on purpose. From 0.4.0 the image installs
the RewardKit that `packages/ge-core/pyproject.toml` pins — the fork carrying the
`agy` judge backend and the `[judge].reference` fix — and this file names no
version of it at all. The script reads the pin, clones that exact commit, builds
the wheel, and passes it in. 0.3.0 carried its own
`harbor-rewardkit[all]==0.1.7` beside a ge-core that pinned the fork; both lines
read as pins, and the pair meant the API could accept `REWARDKIT_JUDGE=agy` and
hand the job to a container that had never heard of `agy`. That cost a real run
(job 3990fc52), which failed at grading with `LLM Provider NOT provided`.

The build also asserts parity: the container's `rewardkit.agents.known_agents()`
must equal `JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]` plus
`UNOFFERED_REWARDKIT_JUDGES` (judges RewardKit registers that GE does not offer: `fx`),
every offered judge must have its CLI on `PATH`, and the staged wheel's commit must be the one
ge-core declares. It records the answers in labels
(`com.generalenvironments.verifier.*`) so the worker can check the same thing at
startup without starting a container — see
`services/worker/src/ge_worker/verifier_parity.py`.

**Size: 550 MB** of pinned Python dependencies (the table below); on disk the
whole image measures 2.22 GB at 0.3.0 and 2.52 GB at 0.4.0 (`docker image ls`,
local linux/arm64). The 300 MB is `agy`: one statically linked Go executable,
208 MB unpacked, and there is no smaller form of it. The dependency breakdown,
since it is worth knowing what you are paying for:

| Component | Size | Removable? |
| --- | --- | --- |
| `litellm` | 115 MB | No — rewardkit's judge engine, installed at the version `uv.lock` resolves (`LITELLM_VERSION`) |
| `pandas` + `numpy` + `onnxruntime` + `fontTools` | ~220 MB | No — pulled by `markitdown` via `magika` |
| `duckdb` | 50 MB | No — the database criteria |
| `asyncpg`, `lxml`, `pillow`, `pypdf`, … | ~80 MB | No |
| python:3.13-slim base + poppler | ~250 MB | No |
| Node 24 | build-dependent | Kept; since 0.4.6 no judge CLI is installed through npm |
| codex and claude-code judge CLIs, each from its digest-checked `pinned_clis.toml` artifact (0.4.6+; npm until 0.4.5) | build-dependent | No — approved agent judges shell out to them |
| `agy` from its digest-checked `pinned_clis.toml` artifact (Antigravity CLI, 0.4.0+; 1.1.21 until 0.4.5) | 208 MB | No — same reason; `REWARDKIT_JUDGE=agy` is an accepted selector |

`markitdown` arrives with `harbor-rewardkit[all]` and is what a **judge** uses
to read a `.docx`/`.pdf`/`.xlsx` listed in `[judge] files`. Dropping to
`[image]` would save ~220 MB and silently break every judge rubric that
references a binary document, so the image keeps it. Note that
`xlsx_cell_equals` does **not** need markitdown — it uses openpyxl, despite
being documented under the `documents` extra.

## How a task uses it

Harbor builds a separate verifier container from **`tests/` as the build
context** (SPEC §5.3). So the image is selected by `tests/Dockerfile`:

```dockerfile
# tests/Dockerfile
FROM ge-verifier:0.4.8
COPY . /tests
```

```toml
# task.toml
artifacts = [{ source = "/app/output.csv" }]

# Declaring this table at all is what selects separate-verifier mode.
[verifier.environment]
```

```bash
# tests/test.sh
#!/bin/bash
exec ge-rewardkit /tests
```

`se task init` writes all three.

### Three ways to get this wrong

1. **Setting `[verifier.environment] docker_image`.** It looks like the right
   key and it is not: harbor then treats the image as owning `/tests` and skips
   uploading the task's own `tests/` directory. Grading dies with
   `/tests/test.sh: No such file or directory`. Select the image through
   `tests/Dockerfile`.
2. **Forgetting `artifacts`.** A separate verifier sees only copied artifacts,
   never live container state (SPEC §5.2a/D9). Declare every file the criteria
   grade, or the verifier grades an empty workspace and everything scores 0.0 —
   which reads exactly like a hard task rather than a broken one. `se task
   validate` checks for this.
3. **Setting `network_mode = "no-network"` on a Mac.** Harbor probes the Docker
   *daemon's* kernel for the nftables support the policy needs and rejects the
   task up front when it is missing — which is the case on Docker Desktop for
   macOS (`ValueError: network_mode='no-network' is not supported by
   EnvironmentType.DOCKER environment`). Turn it on in Linux CI via
   `se task init --no-network`; leave it off locally. The zero-install property
   comes from the image regardless — this only enforces it.

## Version pinning

Two layers, both deliberate:

- **Inside the image**, every dependency is an exact `==` pin in the Dockerfile —
  except RewardKit, which is pinned harder somewhere else. Its 40-hex commit
  lives in `packages/ge-core/pyproject.toml` and appears nowhere here, because
  two exact pins for one thing is how 0.3.0 shipped a verifier that disagreed
  with the platform in front of it. A verifier whose dependencies float is a
  verifier whose grades are not reproducible; a verifier with a *second* pin is
  worse, because it looks reproducible from either file.
- **Outside**, the task pins the image tag in `tests/Dockerfile`. `se task
  validate` fails a task that bases on `:latest`.

`/etc/ge-verifier.json` inside the image records the image version, the Python
version, the resolved version of each recorded package (22 in 0.4.8, 21 in 0.4.7), and — from 0.4.0 — the
RewardKit commit, the baked `agy` version (from 0.4.6, every baked judge CLI's
version as `judge_clis`), and the judge registry, so a stored
grade can be traced to exactly what produced it without the registry still
holding the tag:

```bash
docker run --rm --entrypoint cat ge-verifier:0.4.8 /etc/ge-verifier.json
```

Bump `DEFAULT_VERIFIER_IMAGE` when any pin changes; the build script takes its tag from it.

`DEFAULT_VERIFIER_IMAGE` (`ge_cli_core.harbor.scaffold`) is `ge-verifier:0.4.8`, the tag a
scaffolded task writes; a task keeps the tag its `tests/Dockerfile` pins until it is rebuilt.

## Self-check

The build fails, rather than a grading run failing, if the image cannot grade.
The final layers assert that rewardkit's 23 built-ins and ge-criteria's 23 are
all registered with no shadowing, that `rewardkit --help` runs, and that
`pdftoppm` is present:

```
ok: 23 built-in + 23 ge-criteria
pdftoppm version 25.03.0
```

## Verifying offline grading

```bash
mkdir -p ~/.cache/ge-verifier-example
docker run --rm --network none \
  -v $PWD/images/verifier/example:/tests:ro \
  -v ~/.cache/ge-verifier-example:/logs/verifier \
  ge-verifier:0.4.8
```

`example/tests/` exercises built-in and ge-criteria programmatic dimensions,
plus a judged dimension with no credential. The judged dimension and aggregate
are recorded as errored while `correctness` and `formatting` remain numeric in
`reward.json`, proving a judge failure cannot erase unrelated results.

litellm logs one warning under `--network none` — it tries to fetch a remote
model-cost map and falls back to its local copy. It is harmless and does not
affect programmatic criteria.

`ge-rewardkit` preserves Rewardkit's discovery and aggregation contracts while
isolating judge failures to their dimension. Numeric successes are written to
`reward.json`; terminal judge failures are omitted there and recorded in
`reward-errors.json` with their bounded attempt count. Empty declared evidence
is a deterministic real zero without calling a reference-aware judge.

### Credential-safe error output

Verifier error/detail sidecars are scrubbed before their first write. Exact
values for the platform-supported Anthropic, OpenAI/Codex, and Google judge
environment variables are picked up automatically; provider/JWT shapes and
credential-bearing JSON keys are also masked with the same markers as
`ge_cli_core.scrubber`.

For another LiteLLM provider or a custom judge variable, mount a mode-0600 JSON
array containing the exact credential values and either set
`GE_REWARDKIT_REDACTION_FILE` to its path or pass
`--redaction-file /path/to/values.json`. Values shorter than eight characters
or with fewer than five distinct characters are refused, so an unsafe control
value can never become a global substring replacement. The file is read before
judge discovery and must be mounted read-only/private for the verifier's
lifetime; no raw copy is written to the reward sidecars.

Judge attempt timeouts come from each rubric's `judge.timeout`. Operators may
override them with `--judge-attempt-timeout`, but the shared 570-second budget
always caps the effective timeout below Harbor's 600-second outer limit.
