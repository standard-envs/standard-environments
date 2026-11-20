"""`context/providers.toml` names only functions this package ships, so no arm fails to import."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from review_core.context.providers import load_registry, resolve  # noqa: E402
from review_core.launcher import run  # noqa: E402
from review_core.launcher.run import _store_identity, arms  # noqa: E402


def test_every_provider_with_a_command_names_functions_this_package_ships():
    """The vector and okf rows named modules never copied here (teleprompter PR 5, 2026-11-19):
    `ctx` failed on either store, and a vector run failed before any reviewer started."""
    for row in load_registry().providers.values():
        if row.command:
            for spec in (row.build, row.search, row.related):
                assert callable(resolve(spec)), spec


@pytest.mark.parametrize("arm", ["vector", "okf"])
def test_a_store_of_an_arm_with_no_search_command_is_refused(tmp_path: Path, arm: str):
    """A store nothing here can search is refused, not run as a failed import (vector) or kept
    in the run's record while its reviewers read files (okf; this branch's review, 2026-11-19)."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "manifest.json").write_text(f'{{"provider": "{arm}", "store_sha256": "ab"}}')

    with pytest.raises(ValueError, match="not a context store of an arm with a search command"):
        _store_identity(store)
    assert "vector" not in arms()


def test_an_arm_given_a_row_with_a_command_takes_its_store_with_no_code_edit(tmp_path, monkeypatch):
    """The arms come from the manifest contract and providers.toml (Code rule 4, #2393's second
    review), so a `vector` row with a command makes a vector store usable again."""
    from dataclasses import replace

    registry = load_registry()
    row = replace(registry.providers["okf"], name="vector", command=True)
    extended = replace(registry, providers={**registry.providers, "vector": row})
    monkeypatch.setattr(run, "load_providers", lambda: extended)
    store = tmp_path / "store"
    store.mkdir()
    (store / "manifest.json").write_text('{"provider": "vector", "store_sha256": "ab"}')

    assert "vector" in run.arms()
    assert run._store_identity(store) == ("vector", "ab")


def test_the_runner_rows_give_no_reason_that_names_the_removed_vector_arm():
    """The `codex-net` row's comment said it existed for the vector arm's search (this branch's
    review, 2026-11-19), an arm no row serves any more."""
    rows = Path(__file__).resolve().parents[1] / "src/review_core/launcher/runners.toml"

    assert "vector" not in rows.read_text().lower()
