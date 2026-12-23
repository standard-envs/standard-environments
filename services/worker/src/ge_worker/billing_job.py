"""The `ge-billing` Cloud Run job's entrypoint. This build has no billing pass; a build
with one replaces the last two lines (`_HOSTED_LAUNCHERS`, `build_hosted_image.py`)."""

from __future__ import annotations


# Review note: a production release never runs this bare. Once a pair has been
# released, `resolve_pair` (`scripts/hosted_build_record.py`) falls back to it.
def main() -> None:
    """Fail the execution, so the job never reports a pass that did not run."""
    raise SystemExit("this build has no billing pass")


if __name__ == "__main__":
    main()
