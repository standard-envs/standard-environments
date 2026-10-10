"""Upstream adaptations preserve deterministic image pins and retry authority."""

import io
import json
import subprocess

import pytest

from ge_core.plugins.skill2env._upstream import buildaudit, generator


def test_continued_from_instructions_are_pinned_without_rewriting_heredocs(tmp_path):
    """Audit and rewrite share FROM syntax while preserving heredoc file bodies."""
    path = tmp_path / "Dockerfile"
    path.write_text(
        "# ordinary Dockerfile comment\n"
        "FROM \\\n  python:3.12-slim \\\n  AS build\n"
        "RUN <<EOF\nFROM untrusted:literal\nEOF\nFROM build AS final\n"
    )
    digest = "sha256:" + "a" * 64
    assert buildaudit.external_base_images(path.read_text()) == ["python:3.12-slim"]
    buildaudit.pin_dockerfile_digests(path, {"python:3.12-slim": digest})
    assert buildaudit.external_base_images(path.read_text()) == [
        "python:3.12-slim@" + digest
    ]
    assert "# ordinary Dockerfile comment" in path.read_text()
    assert "FROM untrusted:literal\nEOF" in path.read_text()
    assert "FROM build AS final" in path.read_text()


def test_pinned_registry_mismatch_is_not_retried(monkeypatch):
    """Different manifest bytes cause immediate refusal without transport retries."""
    calls = []

    def inspect(args, **kwargs):
        """Return valid OCI metadata that cannot match the requested digest."""
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, '{"schemaVersion":2}', "")

    monkeypatch.setattr(buildaudit, "_docker", inspect)
    monkeypatch.setattr(buildaudit.time, "sleep", lambda _: None)
    with pytest.raises(buildaudit.BuildAuditError):
        buildaudit.BuildAuditor(registry_attempts=5)._resolve_base(
            "python:3.12@sha256:" + "a" * 64
        )
    assert len(calls) == 1


@pytest.mark.parametrize(
    "event_type,expected",
    [("item.completed", False), ("error", True), ("turn.failed", True)],
)
def test_retry_classification_ignores_agent_messages(
    tmp_path, monkeypatch, event_type, expected
):
    """Only native error events and stderr can classify a provider retry."""
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth,
        image="pinned-image",
        container_args=("--network", "container:fake-enforced"),
    )
    event = {"type": event_type, "message": "HTTP 429 rate limit"}
    if event_type == "item.completed":
        event = {
            "type": event_type,
            "item": {"type": "agent_message", "text": "HTTP 429 rate limit"},
        }
    elif event_type == "turn.failed":
        event = {"type": event_type, "error": {"message": "HTTP 429 rate limit"}}

    class Process:
        """Emit JSON CLI output without launching Docker or a model."""

        def __init__(self, *args, **kwargs):
            """Expose ordinary subprocess streams to the real transcript drain."""
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(json.dumps(event) + "\n")
            self.stderr = io.StringIO("unrelated execution failure\n")

        def wait(self, **kwargs):
            """Return an actual failed-execution status."""
            return 1

    monkeypatch.setattr(generator.subprocess, "Popen", Process)
    try:
        with pytest.raises(generator.GeneratorError) as caught:
            runner._execute_codex(
                workspace=tmp_path,
                prompt="test",
                transcript_path=tmp_path / "transcript.jsonl",
                output_path=tmp_path / "result.json",
                timeout=1,
                state_dir=tmp_path,
                variant_index=0,
            )
        assert generator.retryable_codex_error(caught.value) is expected
    finally:
        runner.close()


@pytest.mark.parametrize(
    "event_type",
    ["agent_message", "command_execution", "error", "turn.failed", "stderr"],
)
def test_native_failure_logs_exclude_source_and_transcripts(
    tmp_path, monkeypatch, caplog, event_type
):
    """Native summaries retain status/classification without echoing any event text."""
    from ge_core.plugins.skill2env import engine

    secret = "opaque-private-login-1234567890"
    private = "PRIVATE_PROJECT_SOURCE_MARKER"
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": secret}}))
    message = (
        "unexpected status 400 Bad Request: The 'gpt-example' model is not supported "
        f"when using this login. {private} {secret}"
    )
    if event_type == "error":
        event = {"type": "error", "message": message}
    elif event_type == "turn.failed":
        event = {"type": "turn.failed", "error": {"message": message}}
    else:
        event = {
            "type": "item.completed",
            "item": {"type": event_type, "text": message, "aggregated_output": message},
        }

    class Process:
        """Exercise the real native stream drain without Docker."""

        def __init__(self, *args, **kwargs):
            """Expose private data in both native streams."""
            self.stdin = io.StringIO()
            self.stdout = io.StringIO(json.dumps(event) + "\n")
            self.stderr = io.StringIO(
                message if event_type == "stderr" else private + secret
            )

        def wait(self, **kwargs):
            """Fail the fake native process."""
            return 1

    monkeypatch.setattr(generator.subprocess, "Popen", Process)
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth,
        image="pinned-image",
        container_args=("--network", "container:fake-enforced"),
    )
    try:
        with pytest.raises(generator.GeneratorError) as caught:
            runner._execute_codex(
                workspace=tmp_path,
                prompt="test",
                transcript_path=tmp_path / "transcript.jsonl",
                output_path=tmp_path / "result.json",
                timeout=1,
                state_dir=tmp_path,
                variant_index=0,
            )
        engine._log_generation_failure(caught.value, "creator")
        assert private not in caplog.text
        assert secret not in caplog.text
        assert "codex_failed" in caplog.text
        if event_type in {"error", "turn.failed", "stderr"}:
            assert "http_status=400 classification=unsupported_model" in caplog.text
        else:
            assert "http_status=" not in caplog.text
            assert "unsupported_model" not in caplog.text
    finally:
        runner.close()
