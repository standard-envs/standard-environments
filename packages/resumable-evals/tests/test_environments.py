import time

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
        ["--mount", "type=tmpfs,target=/tmp"],
        ["--network", "none", "--memory", "2g"],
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
