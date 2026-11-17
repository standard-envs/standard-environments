"""The statistics timing script dumps outputs that two revisions can compare byte for
byte, and times the module it is pointed at."""

import ast
import hashlib
import json
from pathlib import Path
from types import ModuleType

import pytest

from scripts import time_group_statistics as script


def test_a_dump_holds_each_output_as_json_with_repr_floats_and_names_its_hash(
    tmp_path: Path,
) -> None:
    """The file reads back to the exact output (so no float lost a digit), and the line
    printed for it carries the hash of the text written."""
    module = script.load_module(script.MODULE)
    [line] = script.dump(module, ["edges"], tmp_path)
    text = (tmp_path / "edges.json").read_text().rstrip("\n")
    fixture = script.fixtures()["edges"]()
    assert json.loads(text) == module.group_statistics(*fixture)
    assert line == f"edges {hashlib.sha256(text.encode()).hexdigest()} {len(text)}"


def test_the_same_revision_dumps_the_same_bytes_every_time(tmp_path: Path) -> None:
    """Two dumps of one revision are equal files, so a difference between two
    revisions is theirs and not the fixture's."""
    module = script.load_module(script.MODULE)
    script.dump(module, ["flat", "edges"], tmp_path / "a")
    script.dump(module, ["flat", "edges"], tmp_path / "b")
    for name in ("flat", "edges"):
        assert (tmp_path / "a" / f"{name}.json").read_bytes() == (
            tmp_path / "b" / f"{name}.json"
        ).read_bytes()


def test_the_module_flag_runs_the_file_it_names_not_the_working_tree_copy(
    tmp_path: Path,
) -> None:
    """A copy with another bootstrap seed dumps different intervals, and a plain copy
    dumps the same bytes as the working tree's."""
    source = script.MODULE.read_text()
    plain, seeded = tmp_path / "plain.py", tmp_path / "seeded.py"
    plain.write_text(source)
    seeded.write_text(source.replace("SEED = 20261023", "SEED = 1"))
    dumps = {}
    for label, path in (("work", script.MODULE), ("plain", plain), ("seeded", seeded)):
        script.dump(script.load_module(path), ["edges"], tmp_path / label)
        dumps[label] = (tmp_path / label / "edges.json").read_bytes()
    assert dumps["plain"] == dumps["work"]
    assert dumps["seeded"] != dumps["work"]


def test_an_unknown_fixture_name_is_refused_with_the_names_to_choose_from(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A misspelt fixture ends in a usage error that lists the real ones."""
    with pytest.raises(SystemExit) as refused:
        script.main(["--fixture", "nope"])
    assert refused.value.code == 2
    error = capsys.readouterr().err
    assert "unknown fixture ['nope']" in error and "'edges'" in error


def test_a_revision_without_the_timed_parts_still_times_its_whole_call() -> None:
    """An older module that lacks `_duplicate_marks` and the rest gets its whole-call
    line and no part lines, not an AttributeError."""
    older = ModuleType("older")
    real = script.load_module(script.MODULE)
    older.group_statistics = real.group_statistics  # type: ignore[attr-defined]
    lines = script.table(older, ["edges"], repetitions=1, parts=True)
    assert len(lines) == 1 and "group_statistics" in lines[0]


def test_every_function_in_the_script_has_a_docstring_nested_ones_included() -> None:
    """Code rule 2: the wrapper `recorded` builds around each part is a function too, so
    it carries a docstring like the rest."""
    tree = ast.parse(Path(script.__file__).read_text())
    bare = [
        f"{node.name}:{node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        and ast.get_docstring(node) is None
    ]
    assert bare == []


def test_the_timing_table_names_the_fixture_and_each_part_it_times() -> None:
    """One line for the whole call and one per part that ran, `rasch` and `clean`
    among them."""
    module = script.load_module(script.MODULE)
    lines = script.table(module, ["edges"], repetitions=1, parts=True)
    assert lines[0].startswith("edges") and "group_statistics" in lines[0]
    named = " ".join(lines[1:])
    assert all(part in named for part in ("_duplicate_marks", "rasch", "clean"))
