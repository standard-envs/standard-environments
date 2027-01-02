import io
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

from resumable_evals import environments
from resumable_evals.environments import check_mounts


@pytest.mark.parametrize(
    "args",
    [
        ["-v", "pgdata:/var/lib/postgresql/data"],
        ["--volume=pgdata:/var/lib/postgresql/data"],
        ["--mount", "type=volume,source=pgdata,target=/data"],
        ["--mount", "source=pgdata,target=/data"],
        ["-v", "/srv/fixtures:/fixtures"],
        ["-v", "./fixtures:/fixtures:z"],
        ["--mount", "type=bind,source=/srv,target=/srv"],
        ["--mount", "type=bind,source=/srv,target=/srv,readonly=false"],
        ["--mount", "type=bind,source=/srv,target=/srv,ro=0"],
        ["-v=pgdata:/var/lib/postgresql/data"],
        ["-vpgdata:/var/lib/postgresql/data"],
        ["-dv", "/srv/fixtures:/fixtures"],
        ["-itv=/srv/fixtures:/fixtures"],
    ],
)
def test_mounts_that_keep_state_across_attempts_are_refused(args):
    """Named volumes and writable host mounts outlive the container, so they are
    refused."""
    with pytest.raises(ValueError, match="outlives the container"):
        check_mounts(["--network", "none", *args])


@pytest.mark.parametrize(
    "args",
    [
        ["-v", "/var/lib/postgresql/data"],
        ["-v", "/srv/fixtures:/fixtures:ro"],
        ["-v", "/srv/fixtures:/fixtures:ro,z"],
        ["--mount", "type=bind,source=/srv,target=/srv,readonly"],
        ["--mount", "type=bind,source=/srv,target=/srv,readonly=true"],
        ["--mount", "type=bind,source=/srv,target=/srv,ro=1"],
        ["--mount", "type=tmpfs,target=/tmp"],
        ["--network", "none", "--memory", "2g"],
        ["-v=/var/lib/postgresql/data", "-it", "-d"],
        ["-dv", "/srv/fixtures:/fixtures:ro"],
    ],
)
def test_fresh_or_read_only_mounts_are_allowed(args):
    """Anonymous, read-only and tmpfs mounts start fresh each attempt, so they are
    allowed."""
    check_mounts(args)


def test_a_container_that_exits_at_once_is_reported_without_waiting(monkeypatch):
    """``docker start`` returns once the process runs: one check, no 30 s of
    re-checking."""
    calls = []

    def docker(*args, check=True, input=None):
        """Answer as Docker would for a container whose command exits straight away."""
        calls.append(args[0])
        return {"inspect": "false\n", "logs": "boom"}.get(args[0], "")

    monkeypatch.setattr(environments, "_docker", docker)
    env = environments.DockerEnvironment("img", "test-exits")
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="did not start: boom"):
        env.start({})
    assert time.monotonic() - started < 1 and calls.count("inspect") == 1


def test_a_container_gets_its_clock_and_random_dir_without_a_host_temp_folder(
    monkeypatch,
):
    """``docker cp -`` gets a tar of the staged clock and a random dir all can write."""
    sent = {}

    def docker(*args, check=True, input=None):
        """Keep what ``docker cp`` was handed; report the container as running."""
        if args[0] == "cp":
            sent["args"], sent["tar"] = args, input
        return "true\n" if args[0] == "inspect" else ""

    monkeypatch.setattr(environments, "_docker", docker)
    env = environments.DockerEnvironment("img", "test-stage")
    env._write_clock("1700000000.0 1.0\n")
    env.start({})
    assert sent["args"] == ("cp", "-", "test-stage:/run/")
    with tarfile.open(fileobj=io.BytesIO(sent["tar"])) as tar:
        members = {m.name: m for m in tar.getmembers()}
        clock = tar.extractfile("resumable-evals/clock")
        assert clock is not None and clock.read() == b"1700000000.0 1.0\n"
    assert members["resumable-evals"].isdir()
    assert members["resumable-evals/random"].isdir()
    assert members["resumable-evals/random"].mode == 0o777
    assert {m.uid for m in members.values()} == {0}


def test_writes_into_a_running_container_run_as_root(monkeypatch):
    """The clock and put files go into root's staged directory whatever the image's
    USER, so a non-root image can still have its clock pinned."""
    execs = []

    def docker(*args, check=True, input=None):
        """Keep each ``docker exec``; report the container as running."""
        if args[0] == "exec":
            execs.append(args)
        return "true\n" if args[0] == "inspect" else ""

    monkeypatch.setattr(environments, "_docker", docker)
    env = environments.DockerEnvironment("img", "test-user")
    rt = env.start({})
    env._write_clock("1700000000.0 1.0\n")
    rt.put("w.py", "print()")
    assert len(execs) == 2
    assert all(a[:4] == ("exec", "-i", "-u", "0") for a in execs)


def test_a_relative_working_directory_gives_paths_the_harness_can_open(
    tmp_path, monkeypatch
):
    """Paths put in the environment are absolute, since the harness runs inside the
    working directory and opens them from there."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "base").mkdir()
    env = environments.DirEnvironment(Path("base"), Path("work"))
    rt = env.start({})
    path = rt.put("mcp.json", "{}")
    argv, host_env, cwd = rt.command(["cat", path], {})
    done = subprocess.run(argv, env=host_env, cwd=cwd, capture_output=True, text=True)
    assert done.stdout == "{}" and Path(rt.workdir).is_absolute()


def test_a_failed_start_leaves_no_container_behind(monkeypatch):
    """If docker cp fails after docker create, the container and its volumes are
    removed rather than left for the next start."""
    calls = []

    def docker(*args, check=True, input=None):
        """Create works; cp fails."""
        calls.append(args[0])
        if args[0] == "cp":
            raise RuntimeError("docker cp failed: no space left on device")
        return ""

    monkeypatch.setattr(environments, "_docker", docker)
    env = environments.DockerEnvironment("img", "test-cp-fails", volumes={"d": "/d"})
    with pytest.raises(RuntimeError, match="no space"):
        env.start({})
    after = calls[calls.index("cp") + 1 :]
    assert after[:1] == ["rm"] and "volume" in after, calls
