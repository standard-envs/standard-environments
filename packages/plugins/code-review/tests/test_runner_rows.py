"""A card pick (harness and credential kind) finds its runner row; nothing else names a CLI."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from review_core.launcher.runners import RegistryError, load_registry, row_for  # noqa: E402

ROW = """
[{name}]
argv = ["agent", "{{prompt}}"]
stdin = "closed"
metadata = "codex_rollout"
{extra}
[{name}.skills]
copy_to = "{{home}}/skills"
[{name}.permissions]
sandbox = "workspace-write"
writable_roots = ["{{workdir}}"]
network = false
"""


def _registry(tmp_path: Path, *rows: tuple[str, str]) -> dict:
    """A registry of rows, each (name, extra keys)."""
    path = tmp_path / "runners.toml"
    path.write_text("".join(ROW.format(name=name, extra=extra) for name, extra in rows))
    return load_registry(path)


def test_the_packaged_codex_picks_find_their_ci_rows() -> None:
    """A Codex sign-in is codex-ci and a Codex API key codex-ci-key, each as one main agent."""
    registry = load_registry()

    assert row_for(registry, "codex", "sign_in").name == "codex-ci"
    assert row_for(registry, "codex", "api_key").name == "codex-ci-key"
    assert {row_for(registry, "codex", c).team for c in ("sign_in", "api_key")} == {"one"}
    # Rows for evals and laptops name no pick, so an order never lands on one.
    assert registry["codex"].harness is None and registry["codex-net"].credential is None


def test_a_pick_with_no_row_or_two_rows_is_refused_by_name(tmp_path: Path) -> None:
    """The refusal names the pick, so the job log says which row is missing or doubled."""
    pick = 'harness = "agy"\ncredential = "sign_in"\nteam = "separate"'
    registry = _registry(tmp_path, ("a", pick), ("b", pick), ("plain", ""))

    assert row_for(_registry(tmp_path, ("a", pick)), "agy", "sign_in").team == "separate"
    with pytest.raises(RegistryError, match="agy on a sign_in pick: a, b"):
        row_for(registry, "agy", "sign_in")
    with pytest.raises(RegistryError, match="agy on a api_key pick: none"):
        row_for(registry, "agy", "api_key")


@pytest.mark.parametrize("extra", ['credential = "password"', 'team = "pair"'])
def test_a_row_with_an_unknown_credential_or_team_does_not_load(tmp_path: Path, extra: str) -> None:
    """A typo in a row fails the registry, not a review half way through."""
    with pytest.raises(RegistryError):
        _registry(tmp_path, ("bad", extra))
