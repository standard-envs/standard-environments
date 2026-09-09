import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from ge_core.agent_catalog import AgentCatalog, load_agent_catalog
from ge_core.harbor.custom_agents import (
    CUSTOM_AGENT_BINDINGS,
    assert_api_agents_admitted,
    bind_custom_agents,
    custom_agent_binding,
)


def test_catalog_has_all_archipelago_variants_and_unique_ids():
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


def test_source_distribution_contains_packaged_agent_catalog(tmp_path):
    package_root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            "uv",
            "build",
            "--sdist",
            str(package_root),
            "--out-dir",
            str(tmp_path),
            "--no-create-gitignore",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    archive = next(tmp_path.glob("ge_core-*.tar.gz"))
    with tarfile.open(archive) as source_distribution:
        assert any(
            name.endswith("/src/ge_core/data/agent_catalog.json")
            for name in source_distribution.getnames()
        )
    subprocess.run(
        [
            "uv",
            "build",
            "--wheel",
            str(archive),
            "--out-dir",
            str(tmp_path),
            "--no-create-gitignore",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    wheel = next(tmp_path.glob("ge_core-*.whl"))
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from ge_core.agent_catalog import load_agent_catalog; "
                "assert len(load_agent_catalog().items) == 26"
            ),
            str(wheel),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_binding_preserves_identity_model_and_input():
    config = {"agents": [{"name": "archipelago-loop", "model_name": "openai/test"}]}
    result = bind_custom_agents(config)
    assert "import_path" not in config["agents"][0]
    assert result["agents"][0] == {
        "name": "archipelago-loop",
        "model_name": "openai/test",
        "import_path": custom_agent_binding("archipelago-loop").import_path,
    }


def test_binding_does_not_change_native_config_or_trust_custom_import_override():
    native = {"agents": [{"name": "nop"}]}
    assert bind_custom_agents(native) == native
    with pytest.raises(ValueError, match="import path"):
        bind_custom_agents(
            {"agents": [{"name": "archipelago-loop", "import_path": "evil:Agent"}]}
        )
    assert custom_agent_binding("evil:Agent") is None


def test_api_admission_cannot_be_enabled_by_catalog_status():
    assert_api_agents_admitted(["nop", "codex"])
    with pytest.raises(ValueError, match="validation"):
        assert_api_agents_admitted(["archipelago-loop"])
    with pytest.raises(ValueError, match="import paths"):
        assert_api_agents_admitted(["evil:Agent"])


def test_approved_bindings_use_harbor_factory_without_losing_identity(tmp_path):
    from harbor.agents.factory import AgentFactory
    from harbor.models.trial.config import AgentConfig

    for binding in CUSTOM_AGENT_BINDINGS:
        record = next(
            item for item in load_agent_catalog().items if item.id == binding.name
        )
        assert record.upstream_revision == binding.upstream_revision
        entry = bind_custom_agents(
            {
                "agents": [
                    {
                        "name": binding.name,
                        "model_name": "openai/test",
                    }
                ]
            }
        )["agents"][0]
        agent = AgentFactory.create_agent_from_config(
            AgentConfig(**entry),
            logs_dir=tmp_path / binding.name,
        )
        assert agent.name() == binding.name
