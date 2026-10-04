"""Project COPY paths and per-image registry concurrency preserve boundary checks."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from test_upstream_lifecycle import _bundle, _result, _task

from ge_core.plugins.skill2env._upstream import buildaudit, validation
from ge_core.plugins.skill2env._upstream.axes import sample_axes


@pytest.mark.parametrize(
    "instruction", ["COPY repo/tests /app/tests", 'COPY ["repo/tests", "/app/tests"]']
)
def test_project_tests_inside_environment_context_are_supported(tmp_path, instruction):
    """A project's tests are valid assets rather than the sibling Harbor verifier."""
    source = _bundle(tmp_path / "source")
    result = _result(sample_axes(source, 0))
    task = _task(tmp_path / "task", source, result)
    project = task / "environment/repo/tests"
    project.mkdir(parents=True)
    (project / "test_sample.py").write_text("def test_example():\n    assert 1 == 1\n")
    (task / "environment/Dockerfile").write_text(
        "FROM python:3.12-slim\n" + instruction + "\n"
    )
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=source, creator_result=result
    )
    assert checked.ok, checked.errors
    assert checked.checks["privacy"]


@pytest.mark.parametrize(
    "fault", ["parent_path", "auth_file", "codex_directory", "source_provenance"]
)
def test_copy_controls_still_refuse_private_inputs(tmp_path, fault):
    """Parent references, credential files and source provenance remain forbidden."""
    source = _bundle(tmp_path / "source")
    result = _result(sample_axes(source, 0))
    task = _task(tmp_path / "task", source, result)
    instruction = "COPY repo/tests /app/tests"
    if fault == "parent_path":
        instruction = "COPY ../tests /app/tests"
    elif fault == "auth_file":
        (task / "environment/auth.json").write_text('{"token":"FAKE_NOT_A_CREDENTIAL"}')
    elif fault == "codex_directory":
        private = task / "environment/.codex"
        private.mkdir()
        (private / "login.json").write_text('{"token":"FAKE_NOT_A_CREDENTIAL"}')
    else:
        (task / "environment/provenance.txt").write_text(source.source_path)
    (task / "environment/Dockerfile").write_text(
        "FROM python:3.12-slim\n" + instruction + "\n"
    )
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=source, creator_result=result
    )
    assert not checked.ok
    message = (
        "parent paths"
        if fault == "parent_path"
        else "Codex credentials"
        if fault in {"auth_file", "codex_directory"}
        else "source provenance"
    )
    assert any(message in error for error in checked.errors)


@pytest.mark.parametrize("cached", [False, True])
def test_slow_registry_does_not_block_unrelated_or_cached_bases(monkeypatch, cached):
    """An unrelated lookup completes while one registry call is deliberately blocked."""
    auditor = buildaudit.BuildAuditor()
    entered, release, started = Event(), Event(), Event()
    fast = "python:3.12-slim"
    digest = "sha256:" + "b" * 64
    queries = []
    if cached:
        auditor._base_image_cache[fast.casefold()] = digest

    def resolve(reference):
        """Hold one network request until the test releases it, without real I/O."""
        queries.append(reference)
        if reference == "alpine:3.20":
            entered.set()
            assert release.wait(3), "test failed to release the registry request"
        return digest

    def fast_lookup():
        """Confirm the worker started before entering the actual cache method."""
        started.set()
        return auditor._resolve_bases([fast])

    monkeypatch.setattr(auditor, "_resolve_base", resolve)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(auditor._resolve_bases, ["alpine:3.20"])
        try:
            assert entered.wait(1), "slow registry request did not start"
            quick = pool.submit(fast_lookup)
            assert started.wait(1), "unrelated lookup worker did not start"
            assert quick.result(timeout=1) == {fast: digest}
            assert not release.is_set()
        finally:
            release.set()
            assert slow.result(timeout=2) == {"alpine:3.20": digest}
    assert queries.count(fast) == (0 if cached else 1)


def test_concurrent_casefold_equivalent_bases_resolve_once(monkeypatch):
    """Same-key callers share one resolution and the resulting positive cache."""
    auditor = buildaudit.BuildAuditor()
    entered, release, started = Event(), Event(), Event()
    queries = []
    digest = "sha256:" + "c" * 64

    def resolve(reference):
        """Expose an in-flight same-key request without registry access."""
        queries.append(reference)
        entered.set()
        assert release.wait(3), "test failed to release same-key resolution"
        return digest

    def second_lookup():
        """Start a differently cased caller while the first resolution is active."""
        started.set()
        return auditor._resolve_bases(["PYTHON:3.12-SLIM"])

    monkeypatch.setattr(auditor, "_resolve_base", resolve)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(auditor._resolve_bases, ["python:3.12-slim"])
        try:
            assert entered.wait(1)
            second = pool.submit(second_lookup)
            assert started.wait(1)
        finally:
            release.set()
        assert first.result(timeout=2) == {"python:3.12-slim": digest}
        assert second.result(timeout=2) == {"PYTHON:3.12-SLIM": digest}
    assert auditor._resolve_bases(["Python:3.12-Slim"]) == {"Python:3.12-Slim": digest}
    assert queries == ["python:3.12-slim"]


def test_failed_resolution_releases_key_for_retry(monkeypatch):
    """An error cannot cache a result or retain the per-key lock."""
    auditor = buildaudit.BuildAuditor()
    calls = []

    def resolve(reference):
        """Fail once before returning a valid immutable registry digest."""
        calls.append(reference)
        if len(calls) == 1:
            raise buildaudit.RegistryResolutionError("fake transport failure")
        return "sha256:" + "d" * 64

    monkeypatch.setattr(auditor, "_resolve_base", resolve)
    with pytest.raises(buildaudit.RegistryResolutionError):
        auditor._resolve_bases(["alpine:3.20"])
    assert auditor._resolve_bases(["alpine:3.20"]) == {
        "alpine:3.20": "sha256:" + "d" * 64
    }
    assert len(calls) == 2
