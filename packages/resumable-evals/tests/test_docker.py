"""End-to-end in Docker: the environment (container) dies mid-episode and is rebuilt
from its image."""

import json
import os
import shutil
import subprocess
import uuid
from itertools import pairwise
from pathlib import Path

import pytest
from test_orchestrator import Upstream

from resumable_evals.environments import DockerEnvironment
from resumable_evals.orchestrator import Episode
from resumable_evals.recording import Recording

HERE = Path(__file__).parent
IMAGE = "resumable-evals-test:latest"
SHIM_CONTEXT = [
    "--build-context",
    f"randpin={HERE.parent / 'src' / 'resumable_evals' / 'shim'}",
]
RANDPIN = "/usr/local/lib/librandpin.so"
FAKETIME = "/usr/local/lib/libfaketime.so.1"


def docker_ok():
    """Whether a Docker daemon answers."""
    return (
        shutil.which("docker")
        and subprocess.run(["docker", "info"], capture_output=True).returncode == 0
    )


pytestmark = pytest.mark.docker


@pytest.fixture(scope="session", autouse=True)
def docker_daemon():
    """Skip this module's tests when no Docker daemon answers; checked once, when the
    first of them runs, never while the module is imported."""
    if not docker_ok():
        pytest.skip("Docker not available")


# Where the proxies listen. 127.0.0.1 works on macOS (Docker Desktop, colima);
# on a Linux host, set this to the bridge gateway (e.g. 172.17.0.1).
PROXY_BIND = os.environ.get("RESUMABLE_EVALS_TEST_PROXY_BIND", "127.0.0.1")
# Blocks until Postgres accepts TCP connections: postmaster.pid's status line reads
# "ready" with a listen address (the init server listens on none), re-read only on
# inotify events.
PG_READY = [
    "sh",
    "-c",
    'exec python "$RESUMABLE_EVALS_WAITER" file "$RESUMABLE_EVALS_TIMEOUT" '
    "/var/lib/postgresql/data/postmaster.pid "
    r"'\A(?:.*\n){5}\S+\n.*\n\s*ready'",
]


def docker_env(*args, **kwargs) -> DockerEnvironment:
    """A DockerEnvironment whose proxies listen where containers reach them."""
    return DockerEnvironment(*args, proxy_bind=PROXY_BIND, **kwargs)


@pytest.fixture(scope="session")
def image():
    """Build the test image once per session."""
    subprocess.run(
        [
            "docker",
            "build",
            "-q",
            "-t",
            IMAGE,
            *SHIM_CONTEXT,
            "-f",
            str(HERE / "docker" / "Dockerfile"),
            str(HERE),
        ],
        check=True,
        capture_output=True,
    )
    return IMAGE


@pytest.fixture
def shared_dir():
    # Episode directories are no longer mounted into containers; this one is kept under
    # $HOME regardless.
    """A fresh episode directory under the home directory, removed afterwards."""
    d = Path.home() / ".cache" / "resumable-evals-tests" / uuid.uuid4().hex[:8]
    d.mkdir(parents=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def upstream():
    """The scripted model, shut down after the test."""
    up = Upstream()
    yield up
    up.httpd.shutdown()


def test_container_killed_mid_episode_is_rebuilt(image, shared_dir, upstream):
    """A container killed partway through is rebuilt in a new one and the episode
    completes."""
    env = docker_env(image, f"resumable-test-{shared_dir.name}")
    ep = Episode(
        dir=shared_dir / "episode",
        harness=["python", "/opt/eval/fake_harness.py", "{mcp_config}"],
        environment=env,
        mcp_servers={
            "fake": ["python", "/opt/eval/fake_mcp_server.py", "{workdir}/app_data"]
        },
        upstream=upstream.url,
        faketime_lib="/usr/local/lib/libfaketime.so.1",
        timeout=120,
        fault_after_steps=2,
        fault="environment",
    )
    try:
        meta = ep.run()
        assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"], meta
        assert (
            meta["attempts"][0]["reason"] == "fault injected (environment) after step 2"
        )
        assert meta["status"] == "completed" and meta["resumed_from_steps"] == [2]
        assert upstream.hits == 4  # rebuilt steps came from the recording

        # Final state lives in the new container, rebuilt then continued; nothing
        # doubled.
        assert env.exec("cat", "notes.txt").splitlines() == [
            "step 0",
            "step 1",
            "step 2",
        ]
        assert env.exec("cat", "app_data/counter") == "3"
        assert env.exec("cat", "done.txt") == "counted"

        # Inside the container, `date` read the pinned step time, in the original run
        # and on rebuild.
        events = Recording(shared_dir / "episode" / "model.jsonl").events
        for prev, ev in pairwise(events):
            clock = [
                r["content"]
                for r in ev.request["body"]["messages"][-1]["content"]
                if r["tool_use_id"].endswith("_1")
            ]
            assert clock == [f"{int(prev.meta['t'])}\n"]
        assert len(Recording(shared_dir / "episode" / "mcp-fake.jsonl").events) == 3
    finally:
        env.stop()


PG_IMAGE = "resumable-evals-test-pg:latest"


@pytest.fixture(scope="session")
def pg_image():
    """Build the Postgres test image once per session."""
    subprocess.run(
        [
            "docker",
            "build",
            "-q",
            "-t",
            PG_IMAGE,
            *SHIM_CONTEXT,
            "-f",
            str(HERE / "docker" / "postgres.Dockerfile"),
            str(HERE),
        ],
        check=True,
        capture_output=True,
    )
    return PG_IMAGE


PSQL = ["psql", "-h", "127.0.0.1", "-U", "postgres", "-qAt", "-c"]


def dangling_volumes():
    """Names of Docker volumes no container uses."""
    return set(
        subprocess.run(
            ["docker", "volume", "ls", "-qf", "dangling=true"],
            capture_output=True,
            text=True,
        ).stdout.split()
    )


def test_postgres_rebuilt_by_reexecution(pg_image, shared_dir, upstream):
    """The design's core case: a database in the environment, lost with the container,
    rebuilt by re-execution.

    The data directory is a named volume, recreated empty for the rebuild; the
    events table is checked against the recording at every step.
    """
    before = dangling_volumes()
    env = docker_env(
        pg_image,
        f"resumable-test-pg-{shared_dir.name}",
        volumes={"pgdata": "/var/lib/postgresql/data"},
    )
    ep = Episode(
        state_probes={
            "events": [*PSQL, "SELECT id, created_at FROM events ORDER BY id"]
        },
        dir=shared_dir / "episode",
        harness=["python", "/opt/eval/fake_harness.py", "{mcp_config}"],
        environment=env,
        mcp_servers={"fake": ["python", "/opt/eval/pg_mcp_server.py"]},
        ready=PG_READY,
        upstream=upstream.url,
        faketime_lib="/usr/local/lib/libfaketime.so.1",
        timeout=180,
        fault_after_steps=2,
        fault="environment",
    )
    try:
        meta = ep.run()
        assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"], meta
        assert meta["resumed_from_steps"] == [2] and upstream.hits == 4

        # Ids and created_at came back identical on the fresh database (the MCP proxy
        # compared them), and each created_at is exactly the pinned time of the step
        # that inserted it.
        tool_events = Recording(shared_dir / "episode" / "mcp-fake.jsonl").events
        step_times = [
            int(e.meta["t"])
            for e in Recording(shared_dir / "episode" / "model.jsonl").events
        ]
        rows = [e.response["result"]["content"][0]["text"] for e in tool_events]
        assert [r.split(" ", 1)[0] for r in rows] == ["1", "2", "3"]
        final = env.exec(
            "psql",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "-At",
            "-c",
            "SELECT id, extract(epoch FROM created_at)::bigint FROM events ORDER BY id",
        ).split()
        assert final == [f"{i + 1}|{t}" for i, t in enumerate(step_times[:3])]
        recorded_states = [
            e.meta["state"]["events"]
            for e in Recording(shared_dir / "episode" / "model.jsonl").events
        ]
        assert (
            recorded_states[-1]["output"].count("\n") == 3
        )  # the probe saw all three rows by the last step
    finally:
        env.stop()
    leftover = subprocess.run(
        ["docker", "volume", "ls", "-q", "--filter", f"name={env.name}"],
        capture_output=True,
        text=True,
    )
    assert leftover.stdout.strip() == ""
    assert dangling_volumes() <= before  # anonymous volumes went with their containers


def hidden_effect_episode(pg_image, shared_dir, upstream, probes):
    """An episode whose MCP server writes a random value the tool result does not
    show."""
    env = docker_env(pg_image, f"resumable-test-hid-{shared_dir.name}")
    ep = Episode(
        dir=shared_dir / "episode",
        harness=["python", "/opt/eval/fake_harness.py", "{mcp_config}"],
        environment=env,
        mcp_servers={
            "fake": [
                "env",
                "PG_HIDDEN_RANDOM=1",
                "python",
                "/opt/eval/pg_mcp_server.py",
            ]
        },
        state_probes=probes,
        ready=PG_READY,
        upstream=upstream.url,
        faketime_lib="/usr/local/lib/libfaketime.so.1",
        timeout=180,
        fault_after_steps=2,
        fault="environment",
        rerun_on_divergence=False,
    )
    return env, ep


def test_hidden_database_difference_is_caught_by_a_state_probe(
    pg_image, shared_dir, upstream
):
    """A state probe on the table catches a write no tool result shows."""
    env, ep = hidden_effect_episode(
        pg_image,
        shared_dir,
        upstream,
        {"side": [*PSQL, "SELECT id, v FROM side ORDER BY id"]},
    )
    try:
        meta = ep.run()
    finally:
        env.stop()
    assert meta["status"] == "diverged"
    report = meta["attempts"][1]["divergence"][0]
    assert (
        report["recording"] == "model.jsonl"
        and "environment state differs: side" in report["detail"]
    )
    assert (
        report["recorded_state"]["side"]["output"] != report["state"]["side"]["output"]
    )


def test_without_a_probe_a_hidden_difference_goes_unseen(
    pg_image, shared_dir, upstream
):
    """Why probes exist: every tool result matches, so the rebuild passes on a
    different database."""
    env, ep = hidden_effect_episode(pg_image, shared_dir, upstream, {})
    try:
        meta = ep.run()
    finally:
        env.stop()
    assert meta["status"] == "completed" and meta["resumed"]


# -- pinned randomness ------------------------------------------------------

DRAWS = r"""
import os, subprocess, uuid
print(uuid.uuid4(), uuid.uuid4())
print(subprocess.run(["mktemp"], capture_output=True, text=True).stdout.strip())
head = subprocess.run(["head", "-c", "8", "/dev/urandom"], capture_output=True)
print(head.stdout.hex())
r, w = os.pipe()
if os.fork() == 0:
    os.write(w, os.urandom(8)); os._exit(0)
os.wait()
print(os.read(r, 8).hex(), os.urandom(8).hex())
"""


def draws_in_fresh_container(image, shared_dir, seed, t=1764000000):
    """The random values a fresh container draws under the shim with ``seed``."""
    env = docker_env(image, f"resumable-test-rnd-{shared_dir.name}")
    env.clock.pin(t)
    boot_env = env.clock.env([FAKETIME, RANDPIN], env.platform) | {
        "RESUMABLE_EVALS_SEED": str(seed),
        "RESUMABLE_EVALS_RANDOM_DIR": env.random_dir,
    }
    try:
        rt = env.start(boot_env)
        argv, host_env, cwd = rt.command(["python", "-c", DRAWS], boot_env)
        out = subprocess.run(
            argv, env=host_env, cwd=cwd, capture_output=True, text=True, check=True
        ).stdout
        errors = subprocess.run(
            ["docker", "exec", env.name, "cat", f"{env.random_dir}/errors"],
            capture_output=True,
            text=True,
        )
        assert errors.returncode != 0, (
            errors.stdout
        )  # nothing fell back to real randomness
        return out.splitlines()
    finally:
        env.stop()


def test_random_shim_replays_in_a_fresh_container(image, shared_dir):
    """With the same seed, fresh containers draw the same random values."""
    first = draws_in_fresh_container(image, shared_dir, seed=0)
    assert draws_in_fresh_container(image, shared_dir, seed=0) == first
    other = draws_in_fresh_container(image, shared_dir, seed=7)
    assert all(a != b for a, b in zip(first, other, strict=True))
    uuid_a, uuid_b = first[0].split()
    assert uuid_a != uuid_b  # two draws in one step differ
    child, parent = first[3].split()
    assert child != parent  # a forked child takes its own stream


def uuid_episode(pg_image, shared_dir, upstream, random_lib):
    """An episode whose MCP server stores database-generated UUIDs."""
    env = docker_env(
        pg_image,
        f"resumable-test-uuid-{shared_dir.name}",
        volumes={"pgdata": "/var/lib/postgresql/data"},
    )
    ep = Episode(
        dir=shared_dir / "episode",
        harness=["python", "/opt/eval/fake_harness.py", "{mcp_config}"],
        environment=env,
        mcp_servers={
            "fake": ["env", "PG_UUID=1", "python", "/opt/eval/pg_mcp_server.py"]
        },
        upstream=upstream.url,
        faketime_lib=FAKETIME,
        random_lib=random_lib,
        ready=PG_READY,  # boot finishes under the start pin, not racing step 0
        timeout=180,
        fault_after_steps=2,
        fault="environment",
        rerun_on_divergence=False,
    )
    return env, ep


def test_without_the_shim_a_database_uuid_diverges(pg_image, shared_dir, upstream):
    """Why the shim exists: gen_random_uuid() differs on the rebuilt database."""
    env, ep = uuid_episode(pg_image, shared_dir, upstream, random_lib=None)
    try:
        meta = ep.run()
    finally:
        env.stop()
    assert meta["status"] == "diverged"
    report = meta["attempts"][1]["divergence"][0]
    assert report["recording"] == "mcp-fake.jsonl" and report["seq"] == 0


def test_with_the_shim_a_database_uuid_replays(pg_image, shared_dir, upstream):
    """With the shim, Postgres generates the same UUIDs again on rebuild."""
    env, ep = uuid_episode(pg_image, shared_dir, upstream, random_lib=RANDPIN)
    try:
        meta = ep.run()
    finally:
        env.stop()
    assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"], meta
    assert meta["resumed_from_steps"] == [2] and upstream.hits == 4
    assert not any("random_fallbacks" in a for a in meta["attempts"])
    rows = [
        e.response["result"]["content"][0]["text"]
        for e in Recording(shared_dir / "episode" / "mcp-fake.jsonl").events
    ]
    uuids = [r.split()[-1] for r in rows]
    assert (
        len(uuids) == 3 and len(set(uuids)) == 3
    )  # distinct, and the first two replayed exactly


# -- background jobs ----------------------------------------------------------


def background_episode(image, shared_dir, settle_timeout):
    """Step 0 starts a one-second job; the model takes two; step 1 reads its output.

    In the original run the job is done before the read. A replay answers at
    once, so without settling the read comes too early.
    """
    up = Upstream(script=[["bg"], ["read"]], delay=2)
    env = docker_env(image, f"resumable-test-bg-{shared_dir.name}")
    ep = Episode(
        dir=shared_dir / "episode",
        harness=["python", "/opt/eval/fake_harness.py", "{mcp_config}"],
        environment=env,
        mcp_servers={
            "fake": ["python", "/opt/eval/fake_mcp_server.py", "{workdir}/app_data"]
        },
        upstream=up.url,
        faketime_lib=FAKETIME,
        settle_timeout=settle_timeout,
        timeout=120,
        fault_after_steps=3,  # after the last step: everything replays
        fault="environment",
        rerun_on_divergence=False,
    )
    return env, ep, up


def test_without_settling_a_background_job_is_read_too_early(image, shared_dir):
    """Without settling, the replay reads the job's output before the job is done."""
    env, ep, up = background_episode(image, shared_dir, settle_timeout=None)
    try:
        meta = ep.run()
    finally:
        env.stop()
        up.httpd.shutdown()
    assert meta["status"] == "diverged"
    assert "missing" in meta["attempts"][1]["divergence"][0]["detail"]


def test_settling_waits_for_a_background_job_as_the_original_run_did(image, shared_dir):
    """Settling holds the reply until the job exits, so the rebuild matches."""
    env, ep, up = background_episode(image, shared_dir, settle_timeout=30)
    try:
        meta = ep.run()
        assert env.exec("cat", "bg.txt") == "done\n"
    finally:
        env.stop()
        up.httpd.shutdown()
    assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"], meta
    assert not any("settle_timeouts" in a for a in meta["attempts"])
    events = Recording(shared_dir / "episode" / "model.jsonl").events
    assert any(
        "fake_harness.py" in p for p in events[1].meta["processes"]
    )  # the list is the container's
    assert not any(
        "sleep 1" in p for p in events[1].meta["processes"]
    )  # the job was done by step 1's reply


# -- isolation ------------------------------------------------------------------


def isolation_episode(image, shared_dir, name, **kw):
    """An episode whose harness searches its container for recordings (snoop)."""
    env = docker_env(image, f"resumable-test-{name}-{shared_dir.name}")
    ep = Episode(
        dir=shared_dir / "episode",
        harness=["python", "/opt/eval/fake_harness.py", "{mcp_config}"],
        environment=env,
        mcp_servers={
            "fake": ["python", "/opt/eval/fake_mcp_server.py", "{workdir}/app_data"]
        },
        upstream=kw.pop("upstream").url,
        faketime_lib=FAKETIME,
        timeout=120,
        **kw,
    )
    return ep, env


def snooped(shared_dir):
    """What each step's snoop found, from the model recording."""
    return [
        r["content"]
        for e in Recording(shared_dir / "episode" / "model.jsonl").events
        for m in e.request["body"]["messages"][-1:]
        if isinstance(m["content"], list)
        for r in m["content"]
        if r["tool_use_id"].endswith("_1")
    ]


def test_recordings_never_enter_the_environment(image, shared_dir):
    """Neither the original container nor the rebuilt one holds the agent's
    transcript or the MCP recording, and neither has a bind mount."""
    up = Upstream(script=[["incr", "snoop"], ["incr", "snoop"]])
    ep, env = isolation_episode(
        image, shared_dir, "iso", upstream=up, fault_after_steps=2, fault="environment"
    )
    try:
        meta = ep.run()
        mounts = json.loads(
            subprocess.run(
                ["docker", "inspect", "-f", "{{json .Mounts}}", env.name],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
    finally:
        env.stop()
        up.httpd.shutdown()
    assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"], meta
    assert [m for m in mounts if m["Type"] == "bind"] == []
    # step 0 in the original run, step 1 after the rebuild
    assert snooped(shared_dir) == ["nothing", "nothing"]
    assert (
        len(Recording(shared_dir / "episode" / "mcp-fake.jsonl").events) == 2
    )  # recorded on the host, through the relay


def test_an_earlier_attempts_archive_never_enters_the_environment(image, shared_dir):
    """After a divergence, the rerun's container cannot find the diverged attempt's
    archived recordings."""
    (shared_dir / "episode" / "diverged-0").mkdir(parents=True)
    (shared_dir / "episode" / "diverged-0" / "model.jsonl").write_text("{}\n")
    earlier = {"attempt": 0, "outcome": "diverged", "resumed_from_step": None}
    saved = {"status": "running", "started": 1.0, "seed": 0, "attempts": [earlier]}
    (shared_dir / "episode" / "episode.json").write_text(json.dumps(saved))
    up = Upstream(script=[["incr", "snoop"]])
    ep, env = isolation_episode(image, shared_dir, "arch", upstream=up)
    try:
        meta = ep.run()
    finally:
        env.stop()
        up.httpd.shutdown()
    assert [a["outcome"] for a in meta["attempts"]] == ["diverged", "completed"], meta
    assert snooped(shared_dir) == ["nothing"]


# -- queued background work -------------------------------------------------------


def queue_episode(pg_image, shared_dir, idle, idle_wait=None):
    """Step 0 places an order; a worker ships it a second later; the model takes two;
    step 1 cancels.

    In the original run the order has shipped, so the cancel is refused. A replay
    is fast enough to cancel it first, unless it waits for the queue to drain.
    """
    up = Upstream(script=[["order"], ["cancel"]], delay=2)
    env = docker_env(pg_image, f"resumable-test-q-{shared_dir.name}")
    ep = Episode(
        dir=shared_dir / "episode",
        harness=["python", "/opt/eval/fake_harness.py", "{mcp_config}"],
        environment=env,
        mcp_servers={"fake": ["python", "/opt/eval/pg_jobs_mcp_server.py"]},
        upstream=up.url,
        faketime_lib=FAKETIME,
        ready=PG_READY,
        idle=idle,
        idle_wait=idle_wait,
        timeout=120,
        fault_after_steps=3,  # after the last step: everything replays
        fault="environment",
        rerun_on_divergence=False,
    )
    return env, ep, up


NO_PENDING = [
    "sh",
    "-c",
    'test "$(psql -h 127.0.0.1 -U postgres -qAt -c '
    """"SELECT count(*) FROM orders WHERE status = 'pending'")" = 0""",
]


# Blocks until the shop's worker reports no pending order (pg_jobs_mcp_server.py writes
# it).
QUEUE_DRAINED = [
    "sh",
    "-c",
    'exec python "$RESUMABLE_EVALS_WAITER" file "$RESUMABLE_EVALS_TIMEOUT" '
    r"/work/pending '\A0\Z'",
]


def test_without_an_idle_check_a_queued_job_is_overtaken(pg_image, shared_dir):
    """Without an idle check, the replay cancels the order before the worker ships
    it."""
    env, ep, up = queue_episode(pg_image, shared_dir, idle=None)
    try:
        meta = ep.run()
    finally:
        env.stop()
        up.httpd.shutdown()
    assert meta["status"] == "diverged"
    assert "cancelled" in meta["attempts"][1]["divergence"][0]["detail"]


def test_an_idle_check_waits_for_queued_jobs_as_the_original_run_did(
    pg_image, shared_dir
):
    """An idle check and an idle wait hold the replay until the queue drains, as it
    had."""
    env, ep, up = queue_episode(
        pg_image, shared_dir, idle=NO_PENDING, idle_wait=QUEUE_DRAINED
    )
    try:
        meta = ep.run()
    finally:
        env.stop()
        up.httpd.shutdown()
    assert [a["outcome"] for a in meta["attempts"]] == ["failed", "completed"], meta
    assert not any("settle_timeouts" in a for a in meta["attempts"])
    events = Recording(shared_dir / "episode" / "model.jsonl").events
    assert events[1].meta["idle"] is True  # shipped while the model thought
    cancel = [
        r["content"] for r in events[2].request["body"]["messages"][-1]["content"]
    ]
    assert cancel == ["order 1 already shipped"]


# -- the waiter, in a real Linux container ----------------------------------------


@pytest.fixture(scope="module")
def waiter_box(image):
    """A running test container with the waiter copied in; removed afterwards."""
    name = f"resumable-test-waiter-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["docker", "run", "-d", "--name", name, image], check=True, capture_output=True
    )
    src = Path(__file__).parent.parent / "src" / "resumable_evals" / "waiter.py"
    subprocess.run(["docker", "cp", str(src), f"{name}:/w.py"], check=True)
    yield name
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def in_box(box, script):
    """Run ``script`` with sh in the container; return its exit code."""
    return subprocess.run(["docker", "exec", box, "sh", "-c", script]).returncode


def test_waiting_for_a_file_whose_directory_does_not_exist_yet(waiter_box):
    """The nearest existing ancestor is watched until the directory appears."""
    script = (
        "(sleep 0.2; mkdir -p /tmp/a/b; echo ready > /tmp/a/b/f) & "
        "exec python /w.py file 5 /tmp/a/b/f ready"
    )
    assert in_box(waiter_box, script) == 0


def test_waiting_for_a_file_that_never_matches_times_out(waiter_box):
    """No match by the timeout: exit 1."""
    assert in_box(waiter_box, "exec python /w.py file 0.3 /tmp/never nothing") == 1


def test_waiting_for_processes(waiter_box):
    """NEED exits per group; gone or missing pids count as exited; else it times out."""
    script = (
        "sleep 0.2 & a=$!; sleep 30 & b=$!; "
        "python /w.py pids 5 1:$a,$b || exit 10; "  # one of two exits
        "python /w.py pids 5 2:$a || exit 11; "  # a group shorter than NEED
        "python /w.py pids 5 1:999999 || exit 12; "  # a pid already gone
        "python /w.py pids 0.3 1:$b; test $? = 1 || exit 13; "  # still running
        "kill $b"
    )
    assert in_box(waiter_box, script) == 0


def test_a_counter_planted_as_a_link_is_not_written_through(image, shared_dir):
    """A counter or error-log name made a symlink is refused, so the shim never
    writes the link's target (the directory is writable by every user)."""
    env = docker_env(image, f"resumable-test-link-{shared_dir.name}")
    env.clock.pin(1764000000)
    boot_env = env.clock.env([FAKETIME, RANDPIN], env.platform) | {
        "RESUMABLE_EVALS_SEED": "0",
        "RESUMABLE_EVALS_RANDOM_DIR": env.random_dir,
    }
    plant = (
        f"echo keep > /tmp/target && ln -s /tmp/target {env.random_dir}/boot-1764000000"
        f" && echo keep > /tmp/log && ln -s /tmp/log {env.random_dir}/errors"
        " && python -c 'import os; os.urandom(8)'; cat /tmp/target /tmp/log"
    )
    try:
        rt = env.start(boot_env)
        argv, host_env, cwd = rt.command(["sh", "-c", plant], boot_env)
        out = subprocess.run(
            argv, env=host_env, cwd=cwd, capture_output=True, text=True
        ).stdout
    finally:
        env.stop()
    assert out == "keep\nkeep\n"  # neither the counter's nor the error log's target


def test_getentropy_fails_rather_than_return_unfilled_bytes(image, tmp_path):
    """With the kernel source failing (seccomp makes getrandom EPERM), getentropy
    reports the error instead of success over an unfilled buffer."""
    profile = tmp_path / "seccomp.json"
    profile.write_text(
        json.dumps(
            {
                "defaultAction": "SCMP_ACT_ALLOW",
                "syscalls": [
                    {"names": ["getrandom"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1}
                ],
            }
        )
    )
    call = (
        "import ctypes; libc = ctypes.CDLL(None, use_errno=True); "
        "b = ctypes.create_string_buffer(16); "
        "print(libc.getentropy(b, 16), ctypes.get_errno())"
    )
    out = subprocess.run(
        ["docker", "run", "--rm", "--security-opt", f"seccomp={profile}"]
        + ["-e", f"LD_PRELOAD={RANDPIN}", "-e", "PYTHONHASHSEED=0"]
        + [image, "python", "-c", call],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "-1 1\n"


def test_a_watched_directory_removed_and_made_again_is_watched_again(waiter_box):
    """A directory replaced by rename is never missing, yet the kernel drops its watch;
    the waiter re-adds it, so a file written in the new one still ends the wait."""
    swap = "import os; os.mkdir('/tmp/n'); os.rename('/tmp/n', '/tmp/r')"
    script = (
        f'mkdir -p /tmp/r && (sleep 0.3; python -c "{swap}"; sleep 0.3; '
        "echo ready > /tmp/r/f) & exec python /w.py file 3 /tmp/r/f ready"
    )
    assert in_box(waiter_box, script) == 0


def test_reading_the_random_device_does_not_move_later_draws(image):
    """The device has a stream of its own, so however much of it a process reads (and
    its feeder reads ahead), the next getrandom gets the same bytes."""
    draw = (
        "import os, sys; n = int(sys.argv[1]); "
        "fd = os.open('/dev/urandom', os.O_RDONLY); "
        "exec('while n: n -= len(os.read(fd, n))'); os.close(fd); "
        "print(os.getrandom(8).hex())"
    )
    script = (
        f'RESUMABLE_EVALS_RANDOM_DIR=/tmp/a python -c "{draw}" 1; '
        f'RESUMABLE_EVALS_RANDOM_DIR=/tmp/b python -c "{draw}" 200000'
    )
    out = subprocess.run(
        ["docker", "run", "--rm", "-e", f"LD_PRELOAD={RANDPIN}"]
        + ["-e", "RESUMABLE_EVALS_SEED=0", "-e", "PYTHONHASHSEED=0"]
        + [image, "sh", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert len(out) == 2 and out[0] == out[1], out


def test_the_random_device_opened_by_a_relative_path_is_pinned(image):
    """Opened relative to /dev (openat with a directory fd), the device is still the
    pinned stream: two fresh processes read the same bytes."""
    draw = (
        "import os; d = os.open('/dev', os.O_RDONLY); "
        "fd = os.open('urandom', os.O_RDONLY, dir_fd=d); print(os.read(fd, 8).hex())"
    )
    script = (
        f'RESUMABLE_EVALS_RANDOM_DIR=/tmp/a python -c "{draw}"; '
        f'RESUMABLE_EVALS_RANDOM_DIR=/tmp/b python -c "{draw}"'
    )
    out = subprocess.run(
        ["docker", "run", "--rm", "-e", f"LD_PRELOAD={RANDPIN}"]
        + ["-e", "RESUMABLE_EVALS_SEED=0", "-e", "PYTHONHASHSEED=0"]
        + [image, "sh", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert len(out) == 2 and out[0] == out[1], out


def test_a_watched_directory_moved_away_and_made_again_is_watched_again(waiter_box):
    """A moved directory keeps its watch (no IN_IGNORED), so the waiter must re-add one
    on the new directory at the path when the old one moves."""
    script = (
        "mkdir -p /tmp/m && (sleep 0.3; mv /tmp/m /tmp/m-old && mkdir /tmp/m; "
        "sleep 0.3; echo ready > /tmp/m/f) & exec python /w.py file 3 /tmp/m/f ready"
    )
    assert in_box(waiter_box, script) == 0


def test_a_signal_to_the_random_device_feeder_does_not_end_its_stream(image):
    """A handled signal interrupts the feeder's blocked write (EINTR); it writes again
    rather than closing, so the reader still gets every byte it asks for."""
    script = (
        "import ctypes, os, signal, time; "
        "signal.signal(signal.SIGUSR1, lambda *a: None); "
        "fd = os.open('/dev/urandom', os.O_RDONLY); time.sleep(0.2); "
        "libc = ctypes.CDLL(None); "
        "[libc.tgkill(os.getpid(), int(t), signal.SIGUSR1) "
        "for t in os.listdir('/proc/self/task') if int(t) != os.getpid()]; "
        "time.sleep(0.1); n = 0\n"
        "while n < 200000:\n"
        "    b = os.read(fd, 200000 - n)\n"
        "    if not b: break\n"
        "    n += len(b)\n"
        "print(n)"
    )
    out = subprocess.run(
        ["docker", "run", "--rm", "-e", f"LD_PRELOAD={RANDPIN}"]
        + ["-e", "RESUMABLE_EVALS_SEED=0", "-e", "RESUMABLE_EVALS_RANDOM_DIR=/tmp/r"]
        + [image, "python", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "200000\n"


def test_a_failed_fdopen_of_the_random_device_leaks_no_descriptor(image):
    """When fopen's fdopen fails (no memory for the FILE), the shim closes the pipe's
    read end, so failures leave none open; each feeder then closes its write end."""
    script = (
        "import ctypes, os\n"
        "def read_ends():\n"
        "    ends = set()\n"
        "    for fd in os.listdir('/proc/self/fd'):\n"
        "        try:\n"
        "            pipe = os.readlink(f'/proc/self/fd/{fd}').startswith('pipe:')\n"
        "            flags = open(f'/proc/self/fdinfo/{fd}').read().split()[3]\n"
        "        except OSError:\n"
        "            continue\n"
        "        if pipe and int(flags, 8) & 3 == 0:\n"
        "            ends.add(fd)\n"
        "    return ends\n"
        "libc = ctypes.CDLL(None); libc.fopen.restype = ctypes.c_void_p\n"
        "before = read_ends()\n"
        "got = [libc.fopen(b'/dev/urandom', b'r') for _ in range(50)]\n"
        "print(got.count(None), len(read_ends() - before))"
    )
    preload = f"{RANDPIN}:/usr/local/lib/libnofdopen.so"
    out = subprocess.run(
        ["docker", "run", "--rm", "-e", f"LD_PRELOAD={preload}"]
        + ["-e", "RESUMABLE_EVALS_SEED=0", "-e", "RESUMABLE_EVALS_RANDOM_DIR=/tmp/r"]
        + [image, "python", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "50 0\n"


def test_a_watched_directory_whose_parent_moves_is_watched_again(waiter_box):
    """Moving an ancestor tells the watched directory nothing, so the waiter watches
    its ancestors' moves too and follows the path into the replacement tree."""
    script = (
        "mkdir -p /tmp/c/s && (sleep 0.3; mv /tmp/c /tmp/c-old && mkdir -p /tmp/c/s; "
        "sleep 0.3; echo ready > /tmp/c/s/f) & "
        "exec python /w.py file 3 /tmp/c/s/f ready"
    )
    assert in_box(waiter_box, script) == 0


def test_the_random_device_opened_nonblocking_never_reports_eagain(image):
    """Like the device, a read right after an O_NONBLOCK open gets bytes, not EAGAIN:
    the pipe is full when open returns, whenever the feeder thread runs."""
    script = (
        "import os\n"
        "ok = 0\n"
        "for _ in range(100):\n"
        "    fd = os.open('/dev/urandom', os.O_RDONLY | os.O_NONBLOCK)\n"
        "    try:\n"
        "        ok += len(os.read(fd, 1)) == 1\n"
        "    except BlockingIOError:\n"
        "        pass\n"
        "    os.close(fd)\n"
        "print(ok)"
    )
    out = subprocess.run(
        ["docker", "run", "--rm", "-e", f"LD_PRELOAD={RANDPIN}"]
        + ["-e", "RESUMABLE_EVALS_SEED=0", "-e", "RESUMABLE_EVALS_RANDOM_DIR=/tmp/r"]
        + [image, "python", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "100\n"


def shim_run(image, script):
    """Run ``script`` in Python under the randomness shim; return its stdout."""
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            f"LD_PRELOAD={RANDPIN}",
            "-e",
            "PYTHONHASHSEED=0",
        ]
        + ["-e", "RESUMABLE_EVALS_SEED=0", "-e", "RESUMABLE_EVALS_RANDOM_DIR=/tmp/r"]
        + [image, "python", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_a_short_counter_write_never_lowers_the_counter(image):
    """A counter update cut short (here by the file size limit) leaves a value no
    lower than the one read, so no later process reuses an issued stream."""
    script = (
        "import os, resource, signal\n"
        "os.makedirs('/tmp/r')\n"
        "open('/tmp/r/boot-0', 'w').write('0123456789\\n')\n"
        "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (3, 3))\n"
        "os.urandom(8)\n"
        "print(int(open('/tmp/r/boot-0').read()))"
    )
    assert int(shim_run(image, script)) >= 123456789


def test_pinned_getrandom_rejects_flags_the_kernel_rejects(image):
    """An unknown flag, or GRND_RANDOM with GRND_INSECURE, is EINVAL as from the
    kernel, not pinned bytes."""
    script = (
        "import errno, os\n"
        "for flags in (0x80, 0x6):\n"
        "    try:\n"
        "        os.getrandom(8, flags)\n"
        "        print('bytes')\n"
        "    except OSError as e:\n"
        "        print(errno.errorcode[e.errno])\n"
        "print(len(os.getrandom(8, os.GRND_NONBLOCK)))"
    )
    assert shim_run(image, script) == "EINVAL\nEINVAL\n8\n"


def test_the_random_device_opened_for_writing_is_the_real_device(image):
    """Only a read-only open gets the pinned pipe; a write open keeps the device's
    write support (writes add entropy and succeed)."""
    script = (
        "import os\n"
        "fd = os.open('/dev/urandom', os.O_WRONLY)\n"
        "print(os.write(fd, b'x'))\n"
        "with open('/dev/urandom', 'r+b', buffering=0) as f:\n"
        "    print(f.write(b'y'), len(f.read(4)))"
    )
    assert shim_run(image, script) == "1\n1 4\n"


def test_a_pinned_device_open_that_fails_is_an_error_not_the_real_device(image):
    """With one descriptor left the device's pipe cannot be made; the open fails with
    EMFILE instead of quietly returning the unpinned device."""
    script = (
        "import errno, os, resource\n"
        "free = os.open('/dev/null', os.O_RDONLY)\n"
        "os.close(free)\n"
        "resource.setrlimit(resource.RLIMIT_NOFILE, (free + 1, free + 1))\n"
        "try:\n"
        "    os.open('/dev/urandom', os.O_RDONLY)\n"
        "    print('opened')\n"
        "except OSError as e:\n"
        "    print(errno.errorcode[e.errno])"
    )
    assert shim_run(image, script) == "EMFILE\n"


def test_a_watched_path_through_a_replaced_symlink_is_watched_again(waiter_box):
    """A symlinked ancestor swapped atomically to a new tree sends the old target no
    event; the waiter watches the link itself too and follows the new one."""
    script = (
        "mkdir -p /tmp/v1/state /tmp/v2/state && ln -s /tmp/v1 /tmp/cur && "
        "(sleep 0.3; echo ready > /tmp/v2/state/f; ln -s /tmp/v2 /tmp/cur.new; "
        "mv -T /tmp/cur.new /tmp/cur) & "
        "exec python /w.py file 3 /tmp/cur/state/f ready"
    )
    assert in_box(waiter_box, script) == 0


def test_a_waited_file_that_is_a_symlink_is_watched_at_its_target(waiter_box):
    """A write to the file a symlinked path points to, in another directory, wakes
    the waiter."""
    script = (
        "mkdir -p /tmp/w /tmp/e && echo busy > /tmp/e/status && "
        "ln -s /tmp/e/status /tmp/w/ready && "
        "(sleep 0.3; echo ready > /tmp/e/status) & "
        "exec python /w.py file 3 /tmp/w/ready ready"
    )
    assert in_box(waiter_box, script) == 0


def test_a_link_into_its_own_directory_keeps_that_directorys_full_watch(waiter_box):
    """A link to a file below its own directory, swapped atomically for one to a
    ready file, still ends the wait."""
    script = (
        "mkdir -p /tmp/p/old /tmp/p/new && echo busy > /tmp/p/old/status && "
        "ln -s old/status /tmp/p/ready && "
        "(sleep 0.3; echo ready > /tmp/p/new/status; "
        "ln -s new/status /tmp/p/ready.new; mv -T /tmp/p/ready.new /tmp/p/ready) & "
        "exec python /w.py file 3 /tmp/p/ready ready"
    )
    assert in_box(waiter_box, script) == 0
