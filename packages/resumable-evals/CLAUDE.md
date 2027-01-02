# resumable-evals

Read `docs/DESIGN.md` before changing behaviour; it is the source of truth for record/rebuild semantics.

- A uv workspace member: `uv run pytest packages/resumable-evals` (add `-m docker` for the Docker tests), `uv run ruff check packages/resumable-evals`. No runtime dependencies in the core modules.
- The record path must stay crash-safe: every event is appended and fsynced before the call it records returns to the caller.
- Never relax result comparison to make a rebuild pass. A mismatch is a divergence to flag, or a volatile field to add to normalization rules, with a test.
- Determinism controls (clock, seeds) apply to the original run as well as the rebuild, or recorded timestamps cannot match.
- Contributor rules for humans are in `CONTRIBUTING.md`; keep the two in sync.
