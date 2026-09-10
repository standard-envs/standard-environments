"""Operator dotenv files cannot influence hermetic tests."""

from pathlib import Path

from ge_core.config import Settings


def test_implicit_operator_dotenv_is_not_loaded(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GE_DATA_DIR", raising=False)
    (tmp_path / ".env").write_text("GE_DATA_DIR=/operator-data\n")
    assert Settings().data_dir != Path("/operator-data")


def test_fixture_dotenv_can_be_loaded_explicitly(tmp_path, monkeypatch):
    monkeypatch.delenv("GE_DATA_DIR", raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"GE_DATA_DIR={tmp_path}/fixture-data\n")
    assert Settings(_env_file=dotenv).data_dir == tmp_path / "fixture-data"
