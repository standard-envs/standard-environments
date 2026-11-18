"""`se models refresh`: ask the platform to list CLI sign-ins' models again."""

from __future__ import annotations

import httpx
from test_push import URL, login, mock_platform  # noqa: F401
from typer.testing import CliRunner

from ge_cli.main import app

runner = CliRunner()
PREFIX = httpx.URL(URL).path

AGY = "1ed2b068-5217-420a-baa1-1cca3492cdd4"
CODEX = "2e6d52ac-f35f-4e09-aba5-07fdd60d32fc"
#: `GET /settings/credentials` rows, trimmed to the fields the command reads.
CREDENTIALS = [
    {"credential_id": AGY, "label": "agy subscription"},
    {"credential_id": CODEX, "label": "codex login"},
]
#: What a refresh that queued nothing prints, naming each reason it can have.
NOTHING_QUEUED = (
    "nothing queued: you hold no sign-in, these sign-ins are revoked, or no CLI with "
    "a cataloged release lists their models\n"
)


def _platform(request: httpx.Request) -> httpx.Response:
    """The credentials list and each sign-in's refresh, as the API answers them."""
    path = request.url.path
    if request.method == "GET" and path.endswith("/settings/credentials"):
        return httpx.Response(200, json=CREDENTIALS)
    if path.endswith(f"/settings/credentials/{AGY}/models/refresh"):
        return httpx.Response(
            200,
            json={"requested": [{"harness": "antigravity-cli", "version": "1.3.6"}]},
        )
    if path.endswith(f"/settings/credentials/{CODEX}/models/refresh"):
        return httpx.Response(200, json={"requested": []})
    return httpx.Response(404, json={"detail": "Not Found"})


def test_refresh_relists_every_sign_in_by_default(login, monkeypatch) -> None:  # noqa: F811
    """With no `--credential`, every sign-in the caller holds is listed again."""
    seen = mock_platform(monkeypatch, _platform)

    result = runner.invoke(app, ["models", "refresh"])

    assert result.exit_code == 0, result.output
    assert "agy subscription: listing antigravity-cli 1.3.6 again" in result.output
    posts = [r.url.path.removeprefix(PREFIX) for r in seen if r.method == "POST"]
    assert posts == [
        f"/settings/credentials/{AGY}/models/refresh",
        f"/settings/credentials/{CODEX}/models/refresh",
    ]
    assert all(r.headers["Authorization"] == f"Bearer {login.key}" for r in seen)


def test_refresh_names_one_credential(login, monkeypatch) -> None:  # noqa: F811
    """`--credential` refreshes that one sign-in and reads no credential list."""
    seen = mock_platform(monkeypatch, _platform)

    result = runner.invoke(app, ["models", "refresh", "--credential", AGY])

    assert result.exit_code == 0, result.output
    assert [(r.method, r.url.path.removeprefix(PREFIX)) for r in seen] == [
        ("POST", f"/settings/credentials/{AGY}/models/refresh")
    ]


def test_refresh_with_nothing_queued_says_why(login, monkeypatch) -> None:  # noqa: F811
    """2026-11-17: a launcher read no longer lists anything, so an empty refresh says
    what is missing instead of sending the caller to the launcher."""
    mock_platform(monkeypatch, _platform)

    result = runner.invoke(app, ["models", "refresh", "--credential", CODEX])

    assert result.exit_code == 0, result.output
    assert result.output == NOTHING_QUEUED


def test_refresh_with_no_sign_in_names_that_case(login, monkeypatch) -> None:  # noqa: F811
    """Review (2026-11-18): a caller who holds no sign-in queues nothing, and the
    message names that case among its reasons."""
    mock_platform(monkeypatch, lambda request: httpx.Response(200, json=[]))

    result = runner.invoke(app, ["models", "refresh"])

    assert result.exit_code == 0, result.output
    assert result.output == NOTHING_QUEUED


def test_refresh_reports_a_refusal(login, monkeypatch) -> None:  # noqa: F811
    """A refused refresh exits 2 and names the sign-in and the API's detail."""
    mock_platform(
        monkeypatch, lambda _: httpx.Response(404, json={"detail": "Not Found"})
    )

    result = runner.invoke(app, ["models", "refresh", "--credential", AGY])

    assert result.exit_code == 2
    assert f"refresh refused for {AGY}: Not Found" in result.output
