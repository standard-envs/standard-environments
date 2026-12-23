"""The `ge-billing` Cloud Run job's entrypoint. This build has no billing pass; a build
with one replaces the last two lines (`_HOSTED_LAUNCHERS`, `build_hosted_image.py`)."""

from __future__ import annotations


# Review note: production has released a pair, and `resolve_pair`
# (`scripts/hosted_build_record.py`) then falls back to it, so no release there runs
# this bare. An environment that never had one has no pass to run, and exiting 0
# would report a pass that did not happen.
def main() -> None:
    """Fail the execution, so the job never reports a pass that did not run."""
    raise SystemExit("this build has no billing pass")


if __name__ == "__main__":
    main()
