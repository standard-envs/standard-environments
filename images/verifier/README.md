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
# Context is the repo root, because the build copies packages/ge-criteria.
docker build -t ge-verifier:0.1.0 -f images/verifier/Dockerfile .
```

**Size: 1.17 GB** (linux/arm64). The breakdown, since it is worth knowing what
you are paying for:

| Component | Size | Removable? |
| --- | --- | --- |
| `litellm` | 115 MB | No — rewardkit's judge engine |
| `pandas` + `numpy` + `onnxruntime` + `fontTools` | ~220 MB | No — pulled by `markitdown` via `magika` |
| `duckdb` | 50 MB | No — the database criteria |
| `asyncpg`, `lxml`, `pillow`, `pypdf`, … | ~80 MB | No |
| python:3.12-slim base + poppler | ~250 MB | No |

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
FROM ge-verifier:0.1.0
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
exec rewardkit /tests
```

`ge task init` writes all three.

### Three ways to get this wrong

1. **Setting `[verifier.environment] docker_image`.** It looks like the right
   key and it is not: harbor then treats the image as owning `/tests` and skips
   uploading the task's own `tests/` directory. Grading dies with
   `/tests/test.sh: No such file or directory`. Select the image through
   `tests/Dockerfile`.
2. **Forgetting `artifacts`.** A separate verifier sees only copied artifacts,
   never live container state (SPEC §5.2a/D9). Declare every file the criteria
   grade, or the verifier grades an empty workspace and everything scores 0.0 —
   which reads exactly like a hard task rather than a broken one. `ge task
   validate` checks for this.
3. **Setting `network_mode = "no-network"` on a Mac.** Harbor probes the Docker
   *daemon's* kernel for the nftables support the policy needs and rejects the
   task up front when it is missing — which is the case on Docker Desktop for
   macOS (`ValueError: network_mode='no-network' is not supported by
   EnvironmentType.DOCKER environment`). Turn it on in Linux CI via
   `ge task init --no-network`; leave it off locally. The zero-install property
   comes from the image regardless — this only enforces it.

## Version pinning

Two layers, both deliberate:

- **Inside the image**, every dependency is an exact `==` pin in the Dockerfile.
  A verifier whose dependencies float is a verifier whose grades are not
  reproducible.
- **Outside**, the task pins the image tag in `tests/Dockerfile`. `ge task
  validate` fails a task that bases on `:latest`.

`/etc/ge-verifier.json` inside the image records the image version, the Python
version, and the resolved version of all 16 pinned packages, so a stored grade
can be traced to exactly what produced it without the registry still holding
the tag:

```bash
docker run --rm ge-verifier:0.1.0 cat /etc/ge-verifier.json
```

Bump `IMAGE_VERSION` and the tag together when any pin changes.

## Self-check

The build fails, rather than a grading run failing, if the image cannot grade.
The final layers assert that rewardkit's 23 built-ins and ge-criteria's 23 are
all registered with no shadowing, that `rewardkit --help` runs, and that
`pdftoppm` is present:

```
ok: 23 built-in + 23 ge-criteria
pdftoppm version 22.12.0
```

## Verifying offline grading

```bash
docker run --rm --network none \
  -v /path/to/workspace:/app:ro \
  -v $PWD/images/verifier/example/tests:/tests:ro \
  -v /tmp/out:/out \
  ge-verifier:0.1.0 \
  rewardkit /tests --workspace /app --output /out/reward.json
```

`example/tests/` grades a small workbook and exercises both a built-in and
ge-criteria across two reward dimensions. With `--network none` it prints
`correctness: 1.0 / formatting: 1.0 / reward: 1.0`.

litellm logs one warning under `--network none` — it tries to fetch a remote
model-cost map and falls back to its local copy. It is harmless and does not
affect programmatic criteria.
