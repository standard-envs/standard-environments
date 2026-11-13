"""An order reaches each agent: its env file whole, its files in the agent's own home."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from review_core import cli  # noqa: E402
from review_core.launcher.runners import agent_env, load_registry, read_env_file  # noqa: E402

GATEWAY = "https://gateway.standardenvs.com/k/anthro_4_2_api/claude-haiku-5-5"


def _order(tmp_path: Path) -> tuple[Path, Path]:
    """(env file, files folder) as `review_core.ci.order` lays an API-key order out."""
    env_file, files = tmp_path / "run.env", tmp_path / "order-home"
    env_file.write_text(f"ANTHROPIC_BASE_URL={GATEWAY}\nANTHROPIC_API_KEY=se_k9Q2k9Q2\n")
    (files / ".codex").mkdir(parents=True)
    (files / ".codex" / "config.toml").write_text('model_provider = "ge_gateway"\n')
    return env_file, files


def test_every_variable_of_the_orders_env_file_is_read(tmp_path: Path) -> None:
    """The address holds `=` and `/`; the value is everything after the first `=`."""
    env_file, _ = _order(tmp_path)

    assert read_env_file(env_file) == {
        "ANTHROPIC_BASE_URL": GATEWAY,
        "ANTHROPIC_API_KEY": "se_k9Q2k9Q2",
    }
    assert read_env_file(None) == {}


def test_the_orders_files_land_in_each_agents_own_home(tmp_path: Path) -> None:
    """Two agents of one run each get their own copy, as a separate team's members do."""
    env_file, files = _order(tmp_path)
    entry = load_registry()["codex-ci-key"]
    homes = [tmp_path / name / "home" for name in ("correctness", "security")]

    for home in homes:
        home.mkdir(parents=True)
        ctx = {"home": str(home), "workdir": str(tmp_path), "codex_home": str(home / ".codex")}
        env = agent_env(entry, ctx, read_env_file(env_file), files)
        assert env["ANTHROPIC_BASE_URL"] == GATEWAY

    for home in homes:
        assert (home / ".codex" / "config.toml").read_text() == 'model_provider = "ge_gateway"\n'


def test_the_review_command_passes_the_order_and_the_team_to_the_run(
    tmp_path: Path, monkeypatch
) -> None:  # noqa: ANN001
    """--order-env, --home-files and --team reach run_review; no --team leaves its default."""
    seen: list[dict] = []

    def run_review(**kwargs):  # noqa: ANN003, ANN202
        seen.append(kwargs)
        raise SystemExit(0)

    monkeypatch.setattr(cli, "run_review", run_review)
    base = ["review", "--repo", str(tmp_path), "--base", "a", "--head", "b"]
    for extra in (["--order-env", "e", "--home-files", "h", "--team", "separate"], []):
        try:
            cli.main(base + extra)
        except SystemExit:
            pass

    assert (seen[0]["order_env"], seen[0]["home_files"], seen[0]["team"]) == ("e", "h", "separate")
    assert (seen[1]["order_env"], seen[1]["home_files"]) == (None, None) and "team" not in seen[1]
