"""The agent VM counts its environment Compose's services and never shrinks for them."""

from __future__ import annotations

import pytest

import ge_core.gcp_batch.testing  # noqa: F401  # once for this file, not per case
from ge_core.gcp_batch.placement import machine_vcpus
from ge_core.gcp_batch.shape import declared_task, type_memory_mib


def _serving(monkeypatch, toml: bytes, files=None, asked=None) -> None:
    """Make the bundle store answer every digest with *toml* and any *files*, noting
    each pattern list asked for in *asked*."""

    async def fake_read(_storage, _digest, patterns):
        """The asked-for files of every digest, as the bundle store answers."""
        if asked is not None:
            asked.append(list(patterns))
        stored = {"task.toml": toml, **(files or {})}
        return {path: data for path, data in stored.items() if path in patterns}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )


async def _launched(
    tmp_path, monkeypatch, toml: bytes, *, files=None, attempts=None, **kwargs
):
    """Submit through the adapter with *toml* as the task.toml, plus any *files*, and
    *attempts* trials of it (the harness runs two, so a trial never runs alone)."""
    from ge_core.gcp_batch.testing import Harness

    _serving(monkeypatch, toml, files)
    h = Harness(tmp_path)
    spec = h.spec(**kwargs)
    if attempts:
        config = {**spec.harbor_job_config, "n_attempts": attempts}
        spec = spec.model_copy(update={"harbor_job_config": config})
    handle = await h.launch(spec)
    return h, handle


#: `main` asks 2 CPUs and 6 GiB in task.toml, its Docker-in-Docker sidecar 8 CPUs and
#: 16 GiB: a Compose whose services need more than the task's own sizes.
TAU = (
    b'schema_version = "1.4"\n[task]\nname = "test/sizing"\nversion = "1.0.0"\n'
    b'description = "sizing fixture"\nauthors = []\nkeywords = []\n[metadata]\n'
    b"[environment]\ncpus = 2\nmemory_mb = 6144\n"
)
COMPOSE = "environment/docker-compose.yaml"
TAU_COMPOSE = b"""services:
  main:
    volumes: [work:/work]
  docker:
    image: docker:dind
    cpus: 8
    mem_limit: 16g
volumes:
  work: {}
"""
#: Just under e2-standard-4's 16 GiB, so any CPU or memory a sidecar adds shows.
FULL = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 4\nmemory_mb = 15360")


@pytest.mark.usefixtures("provenance_contract")
@pytest.mark.parametrize("in_place", [False, True])
async def test_a_sidecars_limits_size_the_agent_vm(tmp_path, monkeypatch, in_place):
    """tau's 8-CPU sidecar needs a VM holding main and the sidecar, in place or not."""
    h, _ = await _launched(
        tmp_path,
        monkeypatch,
        TAU,
        files={COMPOSE: TAU_COMPOSE},
        graded_in_place=in_place,
    )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 2 + 8
    assert type_memory_mib(request.machine_type) >= 6144 + 16 * 1024


@pytest.mark.parametrize(
    "limits",
    [
        "    cpus: 6\n",
        "    deploy: {resources: {limits: {cpus: '12', memory: 1g}}}\n",
    ],
)
async def test_the_vm_has_at_least_a_services_cpu_limit(tmp_path, monkeypatch, limits):
    """Docker refuses a container CPU limit above the VM's vCPUs, so one service's
    `cpus` over task.toml's 2 sets the floor."""
    compose = f"services:\n  main: {{}}\n  db:\n    image: x\n{limits}".encode()
    h, _ = await _launched(tmp_path, monkeypatch, TAU, files={COMPOSE: compose})
    [request] = h.batch.requests
    wanted = 12 if "12" in limits else 6
    assert machine_vcpus(request.machine_type) >= wanted


def test_the_runner_counts_every_services_limit():
    """tau-indian-banking: `main`'s 2 CPUs and 6 GiB plus the 8-CPU, 16 GiB sidecar."""
    from ge_core.gcp_batch.shape import with_compose

    need = with_compose(declared_task(TAU), {COMPOSE: TAU_COMPOSE})
    assert (need.compose_cpus, need.compose_memory_mib) == (10, 6144 + 16384)


async def test_a_task_without_a_compose_keeps_its_machine(tmp_path, monkeypatch):
    """No Compose file: the machine task.toml alone sizes."""
    h, _ = await _launched(tmp_path, monkeypatch, FULL)
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


#: 12 GiB of the type's 16 GiB: room for a 1 GiB sidecar and the 2 GiB host reserve.
ROOMY = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 4\nmemory_mb = 12288")


@pytest.mark.parametrize(
    ("toml", "compose"),
    [
        (FULL, b"services:\n  main: {}\n  db:\n    image: x\n"),
        (ROOMY, b"services:\n  main: {}\n  db:\n    image: x\n    mem_limit: 1g\n"),
    ],
    ids=["no limits", "memory only"],
)
async def test_a_compose_adding_no_cpu_or_memory_keeps_the_machine(
    tmp_path, monkeypatch, toml, compose
):
    """An unlimited sidecar runs unbounded, so it adds nothing, and a memory limit
    alone adds no CPUs."""
    h, _ = await _launched(tmp_path, monkeypatch, toml, files={COMPOSE: compose})
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


async def test_a_limit_filled_by_a_variable_keeps_the_task_tomls_machine(
    tmp_path, monkeypatch
):
    """sop-bench writes `cpus: ${CPUS}`, which Harbor fills and sizing cannot read: the
    8 CPUs task.toml declares still size the VM, not the default."""
    compose = b"services:\n  main:\n    cpus: '${CPUS}'\n  db:\n    image: x\n"
    big = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 8\nmemory_mb = 16384")
    h, _ = await _launched(tmp_path, monkeypatch, big, files={COMPOSE: compose})
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]


#: task.toml with no `[environment]` size, and with CPUs but no memory.
BARE = TAU.replace(b"[environment]\ncpus = 2\nmemory_mb = 6144\n", b"")
CPUS_ONLY = TAU.replace(b"memory_mb = 6144\n", b"")
#: A small dedicated verifier beside `main`, as a regrade grades it.
SEPARATE = TAU + (
    b'[verifier]\nenvironment_mode = "separate"\n'
    b"[verifier.environment]\ncpus = 2\nmemory_mb = 2048\n"
)


@pytest.mark.parametrize("attempts", [1, 2])
@pytest.mark.parametrize(
    ("toml", "limits"),
    [(BARE, "cpus: 1\n    mem_limit: 1g"), (CPUS_ONLY, "mem_limit: 1g")],
    ids=["no size", "no memory"],
)
async def test_a_small_sidecar_never_shrinks_the_vm_below_task_tomls(
    tmp_path, monkeypatch, toml, limits, attempts
):
    """Harbor leaves a size task.toml omits unlimited, so the base type stays the floor
    and a sidecar's limits cannot turn the task into a fully declared, smaller one."""
    compose = f"services:\n  main: {{}}\n  db:\n    image: x\n    {limits}\n".encode()
    h, _ = await _launched(
        tmp_path, monkeypatch, toml, files={COMPOSE: compose}, attempts=attempts
    )
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


@pytest.mark.parametrize("attempts", [1, 2])
async def test_a_big_sidecar_still_raises_an_unsized_mains_vm(
    tmp_path, monkeypatch, attempts
):
    """With no size for `main`, an 8-CPU sidecar still needs a VM holding its limit."""
    compose = b"services:\n  main: {}\n  db:\n    image: x\n    cpus: 8\n"
    h, _ = await _launched(
        tmp_path, monkeypatch, BARE, files={COMPOSE: compose}, attempts=attempts
    )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 8


@pytest.mark.parametrize("attempts", [1, 2])
async def test_one_unreadable_limit_leaves_every_other_service_counted(
    tmp_path, monkeypatch, caplog, attempts
):
    """`main` takes its CPUs from a variable Harbor fills; the sidecar's literal 8 CPUs
    and 16 GiB still count, and the warning names the service and the field."""
    compose = (
        b"services:\n  main:\n    cpus: '${CPUS}'\n  docker:\n    image: x\n"
        b"    cpus: 8\n    mem_limit: 16g\n"
    )
    with caplog.at_level("WARNING", logger="ge_core.adapters.gcp_batch_runner"):
        h, _ = await _launched(
            tmp_path, monkeypatch, TAU, files={COMPOSE: compose}, attempts=attempts
        )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 2 + 8
    [warning] = [r.getMessage() for r in caplog.records if "Compose" in r.getMessage()]
    assert "main" in warning and "cpus" in warning


BIG = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 8\nmemory_mb = 16384")
EIGHT_CPU_SIDECAR = b"  docker:\n    image: x\n    cpus: 8\n    mem_limit: 16g\n"


@pytest.mark.parametrize("attempts", [1, 2])
async def test_a_sidecars_memory_is_sized_with_the_host_reserve(
    tmp_path, monkeypatch, attempts
):
    """A 16 GiB limit on a sidecar needs the VM to hold it and the 2 GiB the host
    keeps, even where `main` states no memory and the base type is the floor."""
    compose = b"services:\n  main: {}\n  db:\n    image: x\n    mem_limit: 16g\n"
    h, _ = await _launched(
        tmp_path, monkeypatch, CPUS_ONLY, files={COMPOSE: compose}, attempts=attempts
    )
    [request] = h.batch.requests
    assert type_memory_mib(request.machine_type) > 16 * 1024
    assert machine_vcpus(request.machine_type) >= 4


async def test_a_gpu_phase_is_not_refused_for_what_its_cpu_family_cannot_hold(
    tmp_path, monkeypatch
):
    """Eight L4s run on g2-standard-96, which holds a 200 GiB sidecar the e2 default
    family has no type for; the GPU shape sizes that phase, so nothing is refused."""
    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.testing import Harness

    compose = b"services:\n  main: {}\n  db:\n    image: x\n    mem_limit: 200g\n"
    _serving(monkeypatch, TAU, {COMPOSE: compose})
    h = Harness(tmp_path)
    handle = await h.runner.submit(
        h.spec(gpus={"agent": {"count": 8, "types": ["L4"]}})
    )
    assert handle.external_ref is not None
    typed = GcpBatchHandle.model_validate_json(handle.external_ref)
    assert typed.gpu_shapes == {"agent": ["g2-standard-96"]}


async def test_only_the_compose_file_harbor_runs_is_counted(tmp_path, monkeypatch):
    """Harbor passes `docker-compose.yaml` alone to `docker compose`, so a `.yml` beside
    it, which would need 38 vCPUs, sizes nothing."""
    ran = (
        b"services:\n  main: {}\n  db:\n    image: x\n    cpus: 6\n    mem_limit: 1g\n"
    )
    unused = b"services:\n  main: {}\n  db:\n    image: x\n    cpus: 30\n"
    files = {COMPOSE: ran, "environment/docker-compose.yml": unused}
    h, _ = await _launched(tmp_path, monkeypatch, TAU, files=files)
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]


async def test_a_compose_that_cannot_be_read_keeps_the_task_tomls_machine(
    tmp_path, monkeypatch, caplog
):
    """A Compose over the read cap costs only its own limits: task.toml's 8 CPUs still
    size the VM, not the configured default."""
    from ge_core.gcp_batch.testing import Harness
    from ge_core.storage_stream import TooLarge

    async def fake_read(_storage, _digest, patterns):
        """task.toml alone, and the cap's refusal for the Compose beside it."""
        if COMPOSE in patterns:
            raise TooLarge(f"{COMPOSE} is 3145728 bytes, over the 2097152-byte cap")
        return {"task.toml": BIG}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", fake_read
    )
    h = Harness(tmp_path)
    with caplog.at_level("WARNING", logger="ge_core.adapters.gcp_batch_runner"):
        await h.launch(h.spec())
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]
    assert any("Compose unreadable" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "compose",
    [
        b"services: [",
        b"- not a service map\n",
        b"include: [other.yaml]\nservices:\n  main: {}\n",
        b"services:\n  main:\n    extends: {service: base}\n",
    ],
    ids=["invalid YAML", "not a map", "include", "extends"],
)
async def test_a_compose_that_does_not_parse_keeps_the_task_tomls_machine(
    tmp_path, monkeypatch, caplog, compose
):
    """An invalid or unresolvable Compose is counted as absent, with a warning."""
    with caplog.at_level("WARNING", logger="ge_core.adapters.gcp_batch_runner"):
        h, _ = await _launched(tmp_path, monkeypatch, BIG, files={COMPOSE: compose})
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-8"]
    assert any("Compose sizes unreadable" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("main", "field"),
    [
        ("    cpus: " + "9" * 400 + "\n", "cpus"),
        ("    mem_limit: " + "9" * 400 + "\n", "memory"),
        ("    cpus: 0\n", "cpus"),
        ("    mem_limit: 0\n", "memory"),
    ],
    ids=["absurd cpus", "absurd memory", "zero cpus", "zero memory"],
)
async def test_a_main_limit_that_is_not_a_size_is_skipped_with_a_warning(
    tmp_path, monkeypatch, caplog, main, field
):
    """An integer too large to convert, or a zero the task's own floor would hide, is
    one unreadable limit: it is named, and the sidecar's 8 CPUs still count."""
    compose = b"services:\n  main:\n" + main.encode() + EIGHT_CPU_SIDECAR
    with caplog.at_level("WARNING", logger="ge_core.adapters.gcp_batch_runner"):
        h, _ = await _launched(tmp_path, monkeypatch, TAU, files={COMPOSE: compose})
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 2 + 8
    [warning] = [r.getMessage() for r in caplog.records if "Compose" in r.getMessage()]
    assert "main" in warning and field in warning


def _need(toml: bytes, compose: bytes):
    """What the runner counts for *toml* and its environment *compose*."""
    from ge_core.gcp_batch.shape import with_compose

    return with_compose(declared_task(toml), {COMPOSE: compose})


async def test_the_compose_is_parsed_off_the_event_loop(tmp_path, monkeypatch):
    """Parsing a worst-case Compose takes about a second, which must not block the loop
    the worker dispatches every other job on."""
    import threading

    from ge_core.adapters import gcp_batch_runner

    real, threads = gcp_batch_runner.with_compose, []

    def spy(task, files, *, strict):
        """The real count, noting the thread it ran on."""
        threads.append(threading.get_ident())
        return real(task, files, strict=strict)

    monkeypatch.setattr(gcp_batch_runner, "with_compose", spy)
    await _launched(tmp_path, monkeypatch, TAU, files={COMPOSE: TAU_COMPOSE})
    assert threads
    assert threading.get_ident() not in threads


async def test_a_regrade_never_sizes_the_agent_from_its_compose(tmp_path, monkeypatch):
    """A grader-only regrade starts no agent environment, so a sidecar beyond the e2
    ceiling does not refuse it, and its Compose is not even read."""
    from uuid import uuid4

    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.manifest import TASK_PATH_SCHEME
    from ge_core.gcp_batch.testing import Harness

    compose = b"services:\n  main: {}\n  db:\n    image: x\n    mem_limit: 200g\n"
    asked: list[list[str]] = []
    _serving(monkeypatch, SEPARATE, {COMPOSE: compose}, asked)
    h = Harness(tmp_path)
    spec = h.spec()
    source = {
        "action": "regrade",
        "type": "cas",
        "path": f"{TASK_PATH_SCHEME}{'b' * 64}:{uuid4()}",
    }
    config = {
        "tasks": spec.harbor_job_config["tasks"],
        "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
        "source_jobs": [source],
    }
    handle = await h.runner.submit(
        spec.model_copy(update={"harbor_job_config": config})
    )
    assert handle.external_ref is not None
    assert (
        GcpBatchHandle.model_validate_json(handle.external_ref).phase.value == "grader"
    )
    assert all(COMPOSE not in patterns for patterns in asked)


@pytest.mark.parametrize("attempts", [1, 2])
@pytest.mark.parametrize(
    ("main", "need"),
    [
        ("    cpus: 6\n", (6, 6144)),
        ("    mem_limit: 20g\n", (2, 20480)),
        ("    cpus: 6\n    mem_limit: 20g\n", (6, 20480)),
        ("    cpus: 1\n    mem_limit: 1g\n", (2, 6144)),
    ],
    ids=["cpus", "memory", "both", "below task.toml"],
)
async def test_a_main_limit_above_task_tomls_raises_the_need(
    tmp_path, monkeypatch, main, need, attempts
):
    """`main`'s own Compose limits count when they exceed task.toml's 2 CPUs and 6 GiB,
    and never lower them."""
    compose = b"services:\n  main:\n" + main.encode()
    counted = _need(TAU, compose)
    assert (counted.compose_cpus, counted.compose_memory_mib) == need
    h, _ = await _launched(
        tmp_path, monkeypatch, TAU, files={COMPOSE: compose}, attempts=attempts
    )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= need[0]
    assert type_memory_mib(request.machine_type) >= need[1]


@pytest.mark.parametrize("attempts", [1, 2])
async def test_a_deploy_limit_counts_like_a_service_limit(
    tmp_path, monkeypatch, attempts
):
    """`deploy.resources.limits` carries a sidecar's CPUs and memory as `cpus` and
    `mem_limit` do."""
    compose = (
        b"services:\n  main: {}\n  db:\n    image: x\n    deploy:\n"
        b"      resources:\n        limits: {cpus: '3', memory: 20g}\n"
    )
    counted = _need(TAU, compose)
    assert (counted.compose_cpus, counted.compose_memory_mib) == (5, 6144 + 20480)
    h, _ = await _launched(
        tmp_path, monkeypatch, TAU, files={COMPOSE: compose}, attempts=attempts
    )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 5
    assert type_memory_mib(request.machine_type) >= 6144 + 20480


@pytest.mark.parametrize("attempts", [1, 2])
@pytest.mark.parametrize(
    "replicated",
    [
        "    cpus: 3\n    mem_limit: 2g\n    scale: 3\n",
        "    deploy:\n      replicas: 3\n      resources:\n"
        "        limits: {cpus: '3', memory: 2g}\n",
    ],
    ids=["scale", "replicas"],
)
async def test_a_replicated_service_counts_every_replica(
    tmp_path, monkeypatch, replicated, attempts
):
    """Three replicas of a 3-CPU, 2 GiB sidecar add 9 CPUs and 6 GiB to `main`'s 2 CPUs
    and 6 GiB, so the VM holds all of them."""
    compose = b"services:\n  main: {}\n  db:\n    image: x\n" + replicated.encode()
    counted = _need(TAU, compose)
    assert (counted.compose_cpus, counted.compose_memory_mib) == (11, 6144 + 6144)
    h, _ = await _launched(
        tmp_path, monkeypatch, TAU, files={COMPOSE: compose}, attempts=attempts
    )
    [request] = h.batch.requests
    assert machine_vcpus(request.machine_type) >= 11
    assert type_memory_mib(request.machine_type) >= 6144 + 6144


#: 1 CPU and 4 GiB: sized alone this takes e2-standard-2, below the configured type.
SMALL = TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 1\nmemory_mb = 4096")
UNLIMITED = b"services:\n  main: {}\n  db:\n    image: x\n"
LIMITED = UNLIMITED + b"    cpus: 1\n    mem_limit: 1g\n"


@pytest.mark.parametrize(
    ("toml", "limits"),
    [
        (TAU, ""),
        (SMALL, "    mem_limit: 1g\n"),
        (SMALL, "    cpus: 1\n"),
        (SMALL, "    cpus: '${CPUS}'\n    mem_limit: 1g\n"),
    ],
    ids=["no limits", "no CPU limit", "no memory limit", "unreadable CPU limit"],
)
async def test_an_unlimited_sidecar_gets_the_configured_types_vcpus(
    tmp_path, monkeypatch, toml, limits
):
    """A sidecar missing either limit runs unbounded, so the VM never has fewer vCPUs
    than the configured type."""
    compose = UNLIMITED + limits.encode()
    h, _ = await _launched(
        tmp_path, monkeypatch, toml, files={COMPOSE: compose}, attempts=1
    )
    assert [r.machine_type for r in h.batch.requests] == ["e2-standard-4"]


@pytest.mark.parametrize(
    ("toml", "compose", "kwargs", "machine"),
    [
        (SMALL, LIMITED, {}, "e2-standard-2"),
        (SMALL, None, {}, "e2-standard-2"),
        (SMALL, UNLIMITED, {"machine_type": "e2-standard-2"}, "e2-standard-2"),
        (
            TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 8\nmemory_mb = 32768"),
            UNLIMITED,
            {},
            "e2-highmem-8",
        ),
        (
            TAU.replace(b"cpus = 2\nmemory_mb = 6144", b"cpus = 8\nmemory_mb = 8192"),
            UNLIMITED,
            {},
            "e2-standard-8",
        ),
    ],
    ids=[
        "every service limited",
        "no Compose",
        "named type",
        "main above the type",
        "main with more vCPUs",
    ],
)
async def test_other_jobs_are_sized_as_before(
    tmp_path, monkeypatch, toml, compose, kwargs, machine
):
    """A fully limited or absent Compose, a named type and a `main` already above the
    configured type are sized as before, the last with its host reserve."""
    files = {} if compose is None else {COMPOSE: compose}
    h, _ = await _launched(
        tmp_path, monkeypatch, toml, files=files, attempts=1, **kwargs
    )
    assert [r.machine_type for r in h.batch.requests] == [machine]


@pytest.mark.parametrize("placed", ["e2-standard-2", "e2-standard-4", "e2-standard-8"])
async def test_a_group_counts_the_type_an_unlimited_sidecars_job_launches(
    tmp_path, monkeypatch, placed
):
    """A CPU group counts the kept need and the runner sizes on the placed type, so
    both must give the configured type's vCPUs."""
    from ge_core.gcp_batch.machine_types import launched_on
    from ge_core.gcp_batch.testing import Harness

    _serving(monkeypatch, SMALL, {COMPOSE: UNLIMITED})
    h = Harness(tmp_path)
    preflight = h.spec()
    placement = h.spec(machine_type=placed, placement_machine_type=placed)
    for spec in (preflight, placement):
        spec.harbor_job_config.update(n_attempts=1)
    kept = await h.runner.launch_need(preflight)
    await h.launch(placement)
    [request] = h.batch.requests
    assert (launched_on(kept, placed), request.machine_type) == ("e2-standard-4",) * 2
