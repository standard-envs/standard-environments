"""Every web and Python test reading a seeded guide file runs when a push edits it."""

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


def _listed(pattern: str) -> dict[str, str]:
    """The text of each test git lists (tracked or new, not ignored) under *pattern*."""
    listed = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            pattern,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    return {
        test: (ROOT / test).read_text()
        for test in filter(None, listed)
        if (ROOT / test).is_file()
    }


def _seeds() -> list[str]:
    """The manifest and every guide file, by repo path."""
    guides = (ROOT / SEED / "docs_seed").glob("*.json")
    return [
        f"{SEED}docs_seed.json",
        *sorted(f"{SEED}docs_seed/{guide.name}" for guide in guides),
    ]


def test_a_seed_file_edit_selects_every_web_test_that_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A web test git lists naming the manifest or a guide (from `docs_seed` on) runs
    when a push edits only that file; both guide tests always read the manifest."""
    monkeypatch.chdir(ROOT)
    texts = _listed("web/*.test.*")
    seeds = _seeds()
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


def test_a_seed_file_edit_selects_every_python_test_that_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Python test naming the manifest or a guide (from `docs_seed` on), or loading
    every guide through `load_seed_guides`, runs when a push edits only that file."""
    monkeypatch.chdir(ROOT)
    # The row's pattern has no slash, so the selector matches it to a test's basename.
    texts = {
        test: text
        for test, text in _listed("*.py").items()
        if Path(test).name.startswith("test_")
        # This guard spells the call below and lists guides by name, never content.
        and ROOT / test != Path(__file__).resolve()
    }
    loaders = {test for test, text in texts.items() if "load_seed_guides()" in text}
    seeds = _seeds()
    unselected = {}
    for seed in seeds:
        name = seed.removeprefix(SEED)
        readers = loaders | {test for test, text in texts.items() if name in text}
        if missed := readers - set(gate.touched_surfaces([seed])[0]):
            unselected[seed] = sorted(missed)

    assert len(loaders) > 1
    assert unselected == {}
