"""Pin hosted fixture configuration and isolation admission without cloud calls."""

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from scripts.trace_studio_spike import phase2


def _settings():
    """Build synthetic authority without any real identity or secrets."""
    return phase2.Settings.from_environment(
        {
            "TRACE_SPIKE_RELAY_ORIGIN": "https://sta279-test.a.run.app",
            "TRACE_SPIKE_SESSION": "sta279-test",
            "TRACE_SPIKE_LAUNCHER_TOKEN": "synthetic-launcher",
            "TRACE_SPIKE_BOOTSTRAP_TOKEN": "synthetic-browser",
        },
        relay=True,
    )


async def test_failed_admission_does_not_construct_terminal(monkeypatch, tmp_path):
    """The provider isolation proof must precede any browser-visible terminal."""
    sandbox = Mock(
        start=AsyncMock(side_effect=RuntimeError("denied")), close=AsyncMock()
    )
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=sandbox))
    terminal = Mock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    with pytest.raises(RuntimeError, match="denied"):
        await phase2.run_job(_settings(), tmp_path)
    terminal.assert_not_called()
    sandbox.close.assert_awaited_once()


async def test_job_cleans_sandbox_when_launcher_fails(monkeypatch, tmp_path):
    """A failed launcher cannot leave an owned sandbox running."""
    sandbox = Mock(start=AsyncMock(), close=AsyncMock(), proof={"non_root": True})
    sandbox.pty_argv.return_value = ("fixed-fixture",)
    monkeypatch.setattr(phase2, "NamedCloudSandbox", Mock(return_value=sandbox))
    terminal = Mock()
    monkeypatch.setattr(phase2, "PtySession", terminal)
    launcher = AsyncMock(side_effect=RuntimeError("disconnected"))
    monkeypatch.setattr(phase2, "run_launcher", launcher)
    with pytest.raises(RuntimeError, match="disconnected"):
        await phase2.run_job(_settings(), tmp_path)
    assert terminal.call_args.kwargs["env"] == {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "TERM": "xterm-256color",
        "LANG": "C.UTF-8",
    }
    assert terminal.call_args.kwargs["cwd"] == Path("/opt/trace-studio")
    sandbox.close.assert_awaited_once()


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"x-forwarded-proto", b"http")],
        [(b"x-forwarded-proto", b"https"), (b"x-forwarded-proto", b"http")],
    ],
)
async def test_cloud_frontend_missing_or_ambiguous_tls_is_not_promoted(headers):
    """Forwarded transport headers must be an exact HTTPS assertion."""
    app = AsyncMock()
    await phase2.CloudRunTls(app)(
        {"type": "websocket", "scheme": "ws", "headers": headers}, Mock(), Mock()
    )
    assert app.await_args.args[0]["scheme"] == "ws"


async def test_cloud_frontend_promotes_only_scheme():
    """TLS termination may change the scheme, never the requested authority."""
    app = AsyncMock()
    scope = {
        "type": "websocket",
        "scheme": "ws",
        "headers": [(b"x-forwarded-proto", b"https"), (b"host", b"unapproved.invalid")],
    }
    await phase2.CloudRunTls(app)(scope, Mock(), Mock())
    forwarded = app.await_args.args[0]
    assert forwarded["scheme"] == "wss"
    assert forwarded["headers"] == scope["headers"]
    assert scope["scheme"] == "ws"
