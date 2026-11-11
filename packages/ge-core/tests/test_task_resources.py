"""Both Harbor phases and compose sidecars must fit the acquired host."""

import pytest

from ge_core.task_resources import compose_demand, task_resources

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


def test_an_unlimited_sidecar_counts_only_what_the_caller_says():
    """The VM-lane default charges an unlimited sidecar 2 CPUs and 4 GiB; a caller that
    leaves such a sidecar unbounded counts only its set limits, and an unsized main."""
    document = {"services": {"main": {}, "db": {"image": "x", "mem_limit": "1g"}}}
    assert compose_demand(document, 2, 4096) == (4, 5120)
    assert compose_demand(document, 2, 4096, unlimited=(0.0, 0)) == (2, 5120)
    sized = {"services": {"main": {}, "docker": {"cpus": 8, "mem_limit": "16g"}}}
    assert compose_demand(sized, 0, 0, unlimited=(0.0, 0)) == (8, 16384)


def test_a_set_limit_of_zero_is_still_refused():
    """Only a missing limit may count as nothing: `cpus: 0` stays an error."""
    with pytest.raises(ValueError, match="positive"):
        compose_demand({"services": {"db": {"cpus": 0}}}, 2, 4096, unlimited=(0.0, 0))


def test_an_unreadable_limit_is_skipped_only_when_the_caller_names_it():
    """A caller that passes `unreadable` is told each bad limit and counts the rest; the
    default still refuses, as admission does."""
    document = {
        "services": {
            "main": {"cpus": "${CPUS}"},
            "docker": {"cpus": 8, "mem_limit": "16g"},
        }
    }
    seen: list[tuple[str, str]] = []
    assert compose_demand(
        document,
        2,
        6144,
        unlimited=(0.0, 0),
        unreadable=lambda s, f: seen.append((s, f)),
    ) == (10, 6144 + 16384)
    assert seen == [("main", "cpus")]
    with pytest.raises(ValueError):
        compose_demand(document, 2, 6144)


@pytest.mark.parametrize(
    "limit",
    [{"cpus": 0}, {"mem_limit": 0}, {"cpus": 10**400}, {"mem_limit": 10**400}],
    ids=["zero cpus", "zero memory", "absurd cpus", "absurd memory"],
)
def test_a_main_limit_is_checked_before_the_tasks_floor_lifts_it(limit):
    """`cpus: 0` on `main` is refused like the same limit on a sidecar, not floored to
    the task's ask; a caller that passes `unreadable` is told, and counts the ask."""
    document = {"services": {"main": limit}}
    with pytest.raises((ValueError, OverflowError)):
        compose_demand(document, 2, 4096)
    seen: list[tuple[str, str]] = []
    assert compose_demand(
        document, 2, 4096, unreadable=lambda s, f: seen.append((s, f))
    ) == (2, 4096)
    assert [service for service, _ in seen] == ["main"]
