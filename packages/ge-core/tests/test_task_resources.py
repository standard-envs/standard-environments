"""A task Compose's services sum into the CPUs and memory its VM must hold."""

import pytest

from ge_core.task_resources import compose_demand

BASE = """schema_version = "1.4"
[task]
name = "test/sizing"
version = "1.0.0"
description = "sizing fixture"
authors = []
keywords = []
[metadata]
"""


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


def test_a_services_own_limit_wins_over_its_deploy_limit():
    """`cpus` and `mem_limit` come first, each alone; `deploy` fills what is left."""
    deploy = {"resources": {"limits": {"cpus": "3", "memory": "3g"}}}
    for service, demand in (
        ({"deploy": deploy}, (3, 3072)),
        ({"cpus": 1, "deploy": deploy}, (1, 3072)),
        ({"mem_limit": "1g", "deploy": deploy}, (3, 1024)),
    ):
        assert compose_demand({"services": {"db": service}}, 0, 0) == demand


@pytest.mark.parametrize(
    ("deploy", "message"),
    [
        ([1], "deploy must be a map"),
        ({"resources": [1]}, "resource limits must be a map"),
        ({"resources": {"limits": [1]}}, "compose limits must be a map"),
        ({"resources": {"limits": {"cpus": None}}}, "resolved number"),
    ],
)
def test_a_malformed_deploy_limit_is_named(deploy, message):
    """Each level's own refusal, and a CPU limit written with no value is a bad one."""
    with pytest.raises(ValueError, match=message):
        compose_demand({"services": {"db": {"deploy": deploy}}}, 2, 4096)


def test_a_memory_limit_with_no_value_counts_as_missing():
    """Unlike `cpus`, an empty `mem_limit` leaves the service without a limit."""
    unbounded: list[str] = []
    service = {"cpus": 1, "mem_limit": None}
    assert compose_demand(
        {"services": {"db": service}}, 2, 4096, unbounded=unbounded.append
    ) == (3, 8192)
    assert unbounded == ["db"]
