"""Run Analysis refuses a withheld group before writing an empty or partial index."""

from __future__ import annotations

import json

import pytest
import ra_fetch
from ra_common import EXIT_FATAL
from ra_test_support import DATASET, EARLY, request_key


@pytest.mark.parametrize("lookup", ["full", "short", "second-page"])
def test_withheld_lineage_names_the_refusal_without_writing_an_index(api, out, capsys, lookup):
    """A private lineage page is distinct from a legacy empty or shared list row."""
    route = f"/run-groups/{EARLY}/lineage"
    first = request_key(route, {"limit": "200"})
    withheld = {
        "items": [],
        "total": 0,
        "limit": 200,
        "next_cursor": None,
        "trial_data_visible": False,
    }
    group = EARLY[:8] if lookup == "short" else EARLY
    if lookup == "second-page":
        api.world[first] = {**api.world[first], "next_cursor": "next"}
        api.world[request_key(route, {"limit": "200", "cursor": "next"})] = withheld
    else:
        api.world[first] = withheld
    argv = ["--group", group, "--benchmark", DATASET, "--out", str(out)]
    assert ra_fetch.main(argv) == EXIT_FATAL
    error = capsys.readouterr().err
    assert EARLY in error and "withheld trial data" in error
    assert not (out / "run.json").exists()
    assert not api.downloads()


def test_legacy_recording_refuses_withholding_from_the_group_detail(tmp_path, out, api, capsys):
    """A recording can predate the lineage marker and still say evidence was withheld."""
    route = f"/run-groups/{EARLY}"
    (tmp_path / "responses.json").write_text(
        json.dumps(
            {
                route: {**api.world[route], "trial_data_visible": False},
                f"{route}/lineage": {"items": [], "total": 0, "next_cursor": None},
            }
        ),
        encoding="utf-8",
    )
    argv = ["--group", EARLY, "--recorded", str(tmp_path), "--out", str(out)]
    assert ra_fetch.main(argv) == EXIT_FATAL
    error = capsys.readouterr().err
    assert EARLY in error and "withheld trial data" in error
    assert not (out / "run.json").exists()
