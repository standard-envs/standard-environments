"""Run Analysis refuses a withheld group before writing an empty or partial index."""

from __future__ import annotations

import pytest
import ra_fetch
from ra_test_support import DATASET, EARLY, request_key


@pytest.mark.parametrize("lookup", ["full", "short", "second-page"])
def test_withheld_lineage_names_the_refusal_without_writing_an_index(api, out, lookup):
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
    with pytest.raises(ra_fetch.Fatal, match=f"{EARLY}.*withheld"):
        ra_fetch.main(argv)
    assert not (out / "run.json").exists()
    assert not api.downloads()
