"""Every web test that names a seeded guide file runs when a push edits that file."""

import subprocess
from pathlib import Path

import pytest

from scripts import run_touched_tests as gate

ROOT = Path(__file__).resolve().parents[2]
SEED = "services/api/src/ge_api/"
# These read every guide the manifest lists, so they count whatever names they spell.
GUIDE_TESTS = {
    "web/src/components/docs/docs-code.test.ts",
    "web/src/lib/docs-context.test.tsx",
}


def test_a_seed_file_edit_selects_every_web_test_that_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A web test git lists naming the manifest or a guide (from `docs_seed` on) runs
    when a push edits only that file; both guide tests always read the manifest."""
    monkeypatch.chdir(ROOT)
    listed = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "web/*.test.*",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    texts = {
        test: (ROOT / test).read_text() for test in listed if (ROOT / test).is_file()
    }
    seeds = [
        f"{SEED}docs_seed.json",
        *sorted(
            f"{SEED}docs_seed/{guide.name}"
            for guide in (ROOT / SEED / "docs_seed").glob("*.json")
        ),
    ]
    unselected = {}
    for seed in seeds:
        name = seed.removeprefix(SEED)
        readers = {test for test, text in texts.items() if name in text}
        if name == "docs_seed.json":
            readers |= GUIDE_TESTS
        if missed := readers - set(gate.web_readers([seed])):
            unselected[seed] = sorted(missed)

    assert len(seeds) > 1
    assert unselected == {}
