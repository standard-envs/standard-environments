# Contributing

## Setup

```sh
uv run pytest packages/resumable-evals
uv run pytest packages/resumable-evals -m docker
uv run ruff check packages/resumable-evals
```

The Docker tests (`tests/test_docker.py`) carry the repository's `docker` marker, so a plain run deselects them; `-m docker` (or `make test-docker`) runs them. They build two small images and skip when Docker isn't available. On a Linux host, set `RESUMABLE_EVALS_TEST_PROXY_BIND` to the Docker bridge gateway so containers can reach the proxies:

```sh
export RESUMABLE_EVALS_TEST_PROXY_BIND=$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}')
```

## Ground rules

Read [docs/DESIGN.md](docs/DESIGN.md) before changing behaviour; it is the source of truth for record and rebuild semantics.

- **No runtime dependencies** in the core modules (`src/resumable_evals`). Dev tools go in the `dev` dependency group.
- **The record path stays crash-safe.** Every event is appended and fsynced before the call it records returns to the caller.
- **Never relax result comparison to make a rebuild pass.** A mismatch is either a divergence to flag, or a volatile field to add to the normalization rules, with a test.
- **Determinism controls (clock, seeds) apply to the original run as well as the rebuild**, or recorded timestamps cannot match.
- Behaviour changes come with a test, and a Docker test when the behaviour only shows in a real container.
- Keep the README's status and limits honest: claim what a test or a recorded run shows, and say when a cause isn't established.

## Pull requests

The repository's root `CLAUDE.md` rules apply to this package as to every other. Contributions are licensed under the Apache License 2.0.
