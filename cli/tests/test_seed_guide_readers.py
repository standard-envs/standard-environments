"""A seeded-guide edit selects the mocked tests that read it."""

from pathlib import Path

import pytest

from scripts import run_touched_tests as gate
from scripts.repo_scans import scanned_files

SEED = "services/api/src/ge_api/"
MANIFEST = f"{SEED}docs_seed.json"
GUIDE = f"{SEED}docs_seed/runs.json"
FOLDER = f"{SEED}docs_seed/"
MEDIA = f"{SEED}docs_seed/media/board.mp4"
#: The API tests the reader check lists (grammar: `scripts/repo_scans.py`).
SCANS = ("services/api/tests/test_*.py",)

WEB_MANIFEST = "web/src/components/docs/docs-code.test.ts"
WEB_FOLDER = "web/src/lib/docs-context.test.tsx"
WEB_ONE = "web/src/components/analyze-board/analyze-board.test.tsx"
WEB_NONE = "web/src/lib/unread.test.ts"

PY_NAMED = "services/api/tests/test_named_guide.py"
PY_LOADER = "services/api/tests/test_call_models_guide.py"
PY_NONE = "services/api/tests/test_unrelated.py"

WEB_TEXTS = {
    WEB_MANIFEST: f'read("../{MANIFEST}")\nreaddir("../{FOLDER}")\n',
    WEB_FOLDER: f'read("../{MANIFEST}")\nreaddir("../{FOLDER}")\n',
    WEB_ONE: f'read("../{GUIDE}")\n',
    WEB_NONE: "it('works', () => {})\n",
}
PYTHON_TEXTS = {
    PY_NAMED: f'GUIDE = "{GUIDE}"\n\n\ndef test_named():\n    assert GUIDE\n',
    PY_LOADER: "from ge_api.docs_seed import load_seed_guides\n\n\n"
    "def test_loader():\n    assert load_seed_guides()\n",
    PY_NONE: "def test_unrelated():\n    assert True\n",
}


def _tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A checkout of the mocked readers, with the scans that walk the repo quiet."""
    monkeypatch.chdir(tmp_path)
    for name, text in {**WEB_TEXTS, **PYTHON_TEXTS}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    texts = tuple(PYTHON_TEXTS.items())
    gate._suite_texts.cache_clear()
    monkeypatch.setattr(gate, "_suite_texts", lambda _tree: texts)
    picked = gate.surface_map.Picked(gate.surface_map.NO_MAP, [], {}, 0, 0.0)
    monkeypatch.setattr(gate.surface_map, "pick", lambda *_args: picked)
    monkeypatch.setattr(gate, "launchers_starting", lambda _path: [])
    monkeypatch.setattr(gate, "launchers_reading", lambda _path: [])
    monkeypatch.setattr(gate, "import_readers", lambda _path: [])
    monkeypatch.setattr(gate, "_pytest_plugin_importers", lambda _tree: {})
    monkeypatch.setattr(gate, "_pytest_plugin_readers", lambda _path: [])


def test_a_seed_file_edit_selects_every_web_test_that_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest selects tests naming it or the folder, and one guide selects
    those plus the test that names that guide."""
    _tree(tmp_path, monkeypatch)
    whole = {WEB_MANIFEST, WEB_FOLDER}

    assert set(gate.web_readers([MANIFEST])) == whole
    assert set(gate.web_readers([GUIDE])) == whole | {WEB_ONE}
    assert gate.web_readers([MEDIA]) == []


def test_a_seed_file_edit_selects_every_python_test_that_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guide selects the test naming it and every loader, and a media file selects
    neither, since no loader row matches it."""
    _tree(tmp_path, monkeypatch)
    loaders = set(gate.GUIDE_READERS) & set(PYTHON_TEXTS)

    guide = set(gate.touched_surfaces([GUIDE])[0])
    manifest = set(gate.touched_surfaces([MANIFEST])[0])
    media = set(gate.touched_surfaces([MEDIA])[0])

    assert loaders == {PY_LOADER}
    assert guide == loaders | {PY_NAMED}
    assert manifest == loaders
    assert media == set()


def test_every_seed_loader_is_a_guide_reader() -> None:
    """The API tests calling `load_seed_guides(` are exactly `GUIDE_READERS`, so a new
    caller or a dropped row fails here instead of being skipped on a guide edit."""
    root = Path(gate.__file__).resolve().parents[1]
    callers = {
        str(path.relative_to(root))
        for path in scanned_files(root, SCANS, untracked=True)
        if "load_seed_guides(" in path.read_text()
    }

    assert callers == set(gate.GUIDE_READERS)
