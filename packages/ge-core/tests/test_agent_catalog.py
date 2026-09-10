import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from ge_core.agent_catalog import AgentCatalog, load_agent_catalog


def test_catalog_has_reviewed_direct_policies_and_unique_ids():
    catalog = load_agent_catalog()
    ids = [item.id for item in catalog.items]
    assert len(ids) == len(set(ids))
    assert {
        "archipelago-loop",
        "archipelago-loop-truncated-tools",
        "archipelago-react-toolbelt",
        "archipelago-singleshot",
        "archipelago-responses",
        "handbook-openhands",
    } <= set(ids)
    root = Path(__file__).resolve().parents[3]
    assert all((root / item.docs_path).is_file() for item in catalog.items)


def test_duplicate_catalog_identity_is_rejected():
    item = load_agent_catalog().items[0]
    with pytest.raises(ValueError, match="duplicate"):
        AgentCatalog(items=[item, item])


def test_unknown_catalog_fields_are_rejected():
    item = load_agent_catalog().items[0].model_dump()
    item["install_runner"] = True
    with pytest.raises(ValueError):
        AgentCatalog.model_validate({"schema_version": 1, "items": [item]})


def test_malformed_packaged_catalog_is_rejected(monkeypatch):
    class MalformedCatalogResource:
        def joinpath(self, _name):
            return self

        def is_file(self):
            return True

        def read_text(self, *, encoding):
            assert encoding == "utf-8"
            return "{malformed"

    monkeypatch.setattr(
        "ge_core.agent_catalog.files", lambda _package: MalformedCatalogResource()
    )
    with pytest.raises(ValueError):
        load_agent_catalog()


def _minimal_subprocess_env(tmp_path: Path) -> dict[str, str]:
    temporary_directory = tmp_path / "tmp"
    temporary_directory.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "TMPDIR": str(temporary_directory),
        "UV_OFFLINE": "1",
    }
    if uv_cache_dir := os.environ.get("UV_CACHE_DIR"):
        env["UV_CACHE_DIR"] = uv_cache_dir
    return env


def _run_checked(command: list[str], *, cwd: Path, env: dict[str, str]):
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        timeout=120,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"command failed ({result.returncode}): {command!r}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_source_distribution_contains_packaged_agent_catalog(tmp_path):
    package_root = Path(__file__).resolve().parents[1]
    expected_count = len(load_agent_catalog().items)
    env = _minimal_subprocess_env(tmp_path)
    _run_checked(
        [
            "uv",
            "build",
            "--sdist",
            "--offline",
            str(package_root),
            "--out-dir",
            str(tmp_path),
            "--no-create-gitignore",
        ],
        cwd=tmp_path,
        env=env,
    )
    archive = next(tmp_path.glob("ge_core-*.tar.gz"))
    with tarfile.open(archive) as source_distribution:
        assert any(
            name.endswith("/src/ge_core/data/agent_catalog.json")
            for name in source_distribution.getnames()
        )
    _run_checked(
        [
            "uv",
            "build",
            "--wheel",
            "--offline",
            str(archive),
            "--out-dir",
            str(tmp_path),
            "--no-create-gitignore",
        ],
        cwd=tmp_path,
        env=env,
    )
    wheel = next(tmp_path.glob("ge_core-*.whl"))
    _run_checked(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "import ge_core.agent_catalog as module; "
                "assert sys.argv[1] in module.__file__; "
                "assert len(module.load_agent_catalog().items) == int(sys.argv[2])"
            ),
            str(wheel),
            str(expected_count),
        ],
        cwd=tmp_path,
        env=env,
    )
