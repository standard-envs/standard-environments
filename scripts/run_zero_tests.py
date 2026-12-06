"""Run Zero's npm tests, none of which reaches a database."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_tests(script: str = "test") -> None:
    """Run the npm *script* of `services/zero` from the pushed tree."""
    subprocess.run(
        ["npm", "--prefix", "services/zero", "run", script],
        cwd=ROOT,
        check=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--script", default="test", help="services/zero npm script")
    run_tests(parser.parse_args().script)
