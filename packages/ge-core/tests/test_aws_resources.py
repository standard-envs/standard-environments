"""Both Harbor phases and compose sidecars must fit the acquired host."""

import pytest

from ge_core.aws_batch.resources import task_resources

BASE = """schema_version = "1.4"
[task]
name = "test/sizing"
version = "1.0.0"
description = "sizing fixture"
authors = []
keywords = []
[metadata]
"""


def test_verifier_memory_changes_host_class(tmp_path):
    (tmp_path / "task.toml").write_text(
        BASE
        + """
[environment]
cpus = 2
memory_mb = 4096
[verifier.environment]
cpus = 2
memory_mb = 32768
storage_mb = 153600
"""
    )
    resources = task_resources(tmp_path)
    assert resources.vcpus == 8
    assert resources.memory_mib == 34816
    assert resources.disk_gib == 170


def test_compose_sidecars_add_to_implicit_main_resources(tmp_path):
    (tmp_path / "task.toml").write_text(
        BASE + "[environment]\ncpus = 2\nmemory_mb = 4096\n"
    )
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment/docker-compose.yaml").write_text("""services:
  redis:
    image: redis:test
    cpus: 1
    mem_limit: 1g
""")
    resources = task_resources(tmp_path)
    assert resources.vcpus == 4
    assert resources.memory_mib == 7168


@pytest.mark.parametrize("cpu", [0, -1])
def test_invalid_phase_resources_cannot_hide_behind_larger_verifier(tmp_path, cpu):
    (tmp_path / "task.toml").write_text(
        BASE
        + f"""[environment]
cpus = {cpu}
[verifier.environment]
cpus = 8
"""
    )
    with pytest.raises(ValueError, match="positive"):
        task_resources(tmp_path)
