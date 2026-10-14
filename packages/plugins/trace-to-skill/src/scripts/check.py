"""Check the candidate's shape; the API separately binds it to trusted packet bytes."""

import argparse
from pathlib import Path

from ge_core.skill_refinement import Candidate


def main() -> None:
    """Reject malformed proposals and missing summaries before retaining a report."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    out = parser.parse_args().out
    if (out / "candidate.json").exists():
        Candidate.model_validate_json((out / "candidate.json").read_bytes())
    if not (out / "SUMMARY.md").read_text().strip():
        raise ValueError("a refinement needs a summary")


if __name__ == "__main__":
    main()
