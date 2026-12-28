"""CLI registration of published sandbox images."""

from __future__ import annotations

from contextlib import nullcontext

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push, _sandbox, _sandbox_push
from ge_cli.main import app

DIGEST = "sha256:" + "a" * 64
IMAGE = f"ghcr.io/example/rex-lane@{DIGEST}"


def test_register_published_public_image(monkeypatch: pytest.MonkeyPatch) -> None:
    """A published digest is checked and registered without Docker or a build."""
    calls: list[tuple[str, str, dict]] = []
    registry_calls: list[str] = []

    def request(method: str, path: str, **kwargs: object) -> object:
        """Answer the setup listing and record the registration."""
        calls.append((method, path, kwargs))
        if method == "GET":
            return []
        return {"setup_id": "setup", "revision_id": "revision", "number": 1}

    def registry(request: httpx.Request) -> httpx.Response:
        """Confirm that the public manifest request uses the pinned digest."""
        assert request.method == "HEAD"
        assert request.url.path == f"/v2/example/rex-lane/manifests/{DIGEST}"
        assert "authorization" not in request.headers
        registry_calls.append(request.url.path)
        return httpx.Response(200)

    monkeypatch.setattr(_sandbox, "request", request)
    monkeypatch.setattr(_push, "load_login", lambda: object())
    monkeypatch.setattr(_push, "client", lambda: nullcontext(object()))
    monkeypatch.setattr(
        _sandbox_push, "_docker", lambda *args: pytest.fail("unexpected Docker call")
    )
    original = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: original(transport=httpx.MockTransport(registry)),
    )
    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "push",
            "--published",
            IMAGE,
            "--name",
            "rex-lane",
            "--size",
            "small",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls[-1][0:2] == ("POST", "/sandbox-setups/from-image")
    assert registry_calls == [f"/v2/example/rex-lane/manifests/{DIGEST}"]
    assert calls[-1][2]["json"] == {
        "name": "rex-lane",
        "image": IMAGE,
        "size": "small",
        "registry_secret": None,
    }
    assert all("/images" not in path for _, path, _ in calls)
    assert "Build this setup before launching" in result.stdout


def test_push_checks_platform_and_records_docker_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An amd64 image is tagged, pushed and pinned to Docker's matching digest."""
    calls: list[tuple[str, ...]] = []

    def docker(*args: str) -> str:
        """Answer each Docker invocation as a local amd64 image."""
        calls.append(args)
        if args == ("image", "inspect", "local:latest"):
            return '[{"Os":"linux","Architecture":"amd64"}]'
        if args[0] == "push":
            return f"latest: digest: {DIGEST} size: 123"
        if args[:2] == ("image", "inspect"):
            return f'["{IMAGE}"]'
        return ""

    monkeypatch.setattr(_sandbox_push, "_docker", docker)
    assert (
        _sandbox_push._publish("local:latest", "ghcr.io/example/rex-lane:latest")
        == IMAGE
    )
    assert calls[1:3] == [
        ("tag", "local:latest", "ghcr.io/example/rex-lane:latest"),
        ("push", "ghcr.io/example/rex-lane:latest"),
    ]


def test_wrong_platform_never_pushes(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ARM image is rejected before tag or push."""
    calls: list[tuple[str, ...]] = []

    def docker(*args: str) -> str:
        """Return an ARM inspection result."""
        calls.append(args)
        return '[{"Os":"linux","Architecture":"arm64"}]'

    monkeypatch.setattr(_sandbox_push, "_docker", docker)
    with pytest.raises(_push.PushRefused, match="linux/amd64"):
        _sandbox_push._publish("local", "ghcr.io/example/rex-lane:latest")
    assert calls == [("image", "inspect", "local")]


def test_push_requires_digest_for_target_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An identical digest on another repository cannot validate the target."""

    def docker(*args: str) -> str:
        """Supply a matching digest under the wrong repository."""
        if args == ("image", "inspect", "local"):
            return '[{"Os":"linux","Architecture":"amd64"}]'
        if args[0] == "push":
            return f"digest: {DIGEST}"
        if args[:2] == ("image", "inspect"):
            return f'["ghcr.io/example/other@{DIGEST}"]'
        return ""

    monkeypatch.setattr(_sandbox_push, "_docker", docker)
    with pytest.raises(_push.PushRefused, match="repository digests"):
        _sandbox_push._publish("local", "ghcr.io/example/rex-lane:latest")


def test_anonymous_bearer_and_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Bearer challenge is exchanged; denied pulls give a digest retry."""
    seen: list[tuple[str, str | None]] = []

    def registry(request: httpx.Request) -> httpx.Response:
        """Require an anonymous token for the manifest."""
        seen.append((request.method, request.headers.get("authorization")))
        if request.url.host == "auth.example":
            assert request.url.params["scope"] == "repository:example/rex-lane:pull"
            return httpx.Response(200, json={"token": "anonymous-token"})
        if not request.headers.get("authorization"):
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="https://auth.example/token",service="registry",scope="repository:example/rex-lane:pull"'
                },
            )
        return httpx.Response(200)

    original = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: original(transport=httpx.MockTransport(registry)),
    )
    _sandbox_push._anonymous("ghcr.io", "example/rex-lane", DIGEST, IMAGE)
    assert seen == [("HEAD", None), ("GET", None), ("HEAD", "Bearer anonymous-token")]

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: original(
            transport=httpx.MockTransport(lambda request: httpx.Response(403))
        ),
    )
    with pytest.raises(
        _push.PushRefused, match="--published .* --registry-secret NAME"
    ):
        _sandbox_push._anonymous("ghcr.io", "example/rex-lane", DIGEST, IMAGE)


def test_update_preserves_size_and_sends_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public updates clear an old credential and send the current revision."""
    sent: list[object] = []

    def request(method: str, path: str, **kwargs: object) -> object:
        """Return an existing personal setup and capture the update."""
        if method == "GET":
            return [
                {
                    "name": "rex-lane",
                    "organization_id": None,
                    "revision": {"revision_id": "old"},
                }
            ]
        sent.append(kwargs["json"])
        return {"setup_id": "setup", "revision_id": "new", "number": 2}

    monkeypatch.setattr(_sandbox, "request", request)
    monkeypatch.setattr(_push, "load_login", lambda: object())
    monkeypatch.setattr(_push, "client", lambda: nullcontext(object()))
    monkeypatch.setattr(_sandbox_push, "_anonymous", lambda *args: None)
    result = CliRunner().invoke(
        app, ["sandbox", "push", "--published", IMAGE, "--name", "rex-lane"]
    )
    assert result.exit_code == 0, result.output
    assert sent == [
        {
            "name": "rex-lane",
            "image": IMAGE,
            "registry_secret": None,
            "expected_revision_id": "old",
        }
    ]


def test_registry_selection_prefers_org_and_uses_docker_hub_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Choose the org registry credential without using runtime selection flags."""
    org = "99999999-9999-4999-8999-999999999999"
    personal = {
        "source": "sandbox",
        "kind": "registry",
        "name": "PULL",
        "owner_key": "user:me",
        "hosts": ["docker.io"],
    }
    shared = {
        **personal,
        "owner_key": f"org_member:{org}",
        "hosts": ["index.docker.io"],
    }
    monkeypatch.setattr(
        _sandbox, "_preview", lambda *args, **kwargs: {"entries": [personal, shared]}
    )
    monkeypatch.setattr(_push, "whoami", lambda *args: "me")
    monkeypatch.setattr(_sandbox, "_is_tty", lambda: False)
    _sandbox_push._credential(
        "PULL", "registry-1.docker.io", org, login=object(), client=object()
    )
    monkeypatch.setattr(
        _sandbox, "_preview", lambda *args, **kwargs: {"entries": [personal]}
    )
    with pytest.raises(_push.PushRefused, match="without a terminal"):
        _sandbox_push._credential(
            "PULL", "registry-1.docker.io", org, login=object(), client=object()
        )


def test_docker_hub_official_image_uses_library_path() -> None:
    """The registry API locates an official image under Docker Hub's library."""
    image, server, path, digest = _sandbox_push._published(f"docker.io/alpine@{DIGEST}")
    assert image == f"docker.io/library/alpine@{DIGEST}"
    assert (server, path, digest) == ("registry-1.docker.io", "library/alpine", DIGEST)


def test_empty_published_digest_is_refused() -> None:
    """An empty published argument is reported as an invalid digest."""
    result = CliRunner().invoke(
        app,
        ["sandbox", "push", "--published", "", "--name", "rex-lane", "--size", "small"],
    )
    assert result.exit_code == 2
    assert "--published requires REPO@sha256" in result.stderr


def test_private_registration_skips_anonymous_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A selected registry credential is forwarded to the setup API."""
    sent: list[object] = []

    def request(method: str, path: str, **kwargs: object) -> object:
        """Provide a setup list and capture the new setup."""
        if method == "GET":
            return []
        sent.append(kwargs["json"])
        return {"setup_id": "setup", "revision_id": "revision", "number": 1}

    def refuse_anonymous(*args: object) -> None:
        """Fail the test if a private image is anonymously checked."""
        pytest.fail("private path attempted an anonymous check")

    monkeypatch.setattr(_sandbox, "request", request)
    monkeypatch.setattr(_push, "load_login", lambda: object())
    monkeypatch.setattr(_push, "client", lambda: nullcontext(object()))
    monkeypatch.setattr(
        _sandbox,
        "_preview",
        lambda *args, **kwargs: {
            "entries": [
                {
                    "source": "sandbox",
                    "kind": "registry",
                    "name": "PULL",
                    "owner_key": "user:me",
                    "hosts": ["ghcr.io"],
                }
            ]
        },
    )
    monkeypatch.setattr(_push, "whoami", lambda *args: "me")
    monkeypatch.setattr(_sandbox_push, "_anonymous", refuse_anonymous)
    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "push",
            "--published",
            IMAGE,
            "--name",
            "rex-lane",
            "--size",
            "small",
            "--registry-secret",
            "PULL",
        ],
    )
    assert result.exit_code == 0, result.output
    assert sent == [
        {"name": "rex-lane", "image": IMAGE, "size": "small", "registry_secret": "PULL"}
    ]


def test_private_registry_with_port_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's host-only credential contract rejects registry ports."""
    with pytest.raises(_push.PushRefused, match="without a port"):
        _sandbox_push._credential(
            "PULL", "registry.example:5000", None, login=object(), client=object()
        )


def test_registration_failure_keeps_pushed_digest_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed save reports a copyable published-digest retry."""

    def request(method: str, path: str, **kwargs: object) -> object:
        """Return no setup, then refuse the registration."""
        if method == "GET":
            return []
        raise _sandbox.Refused("setup conflict", 409)

    monkeypatch.setattr(_sandbox, "request", request)
    monkeypatch.setattr(_push, "load_login", lambda: object())
    monkeypatch.setattr(_push, "client", lambda: nullcontext(object()))
    monkeypatch.setattr(_sandbox_push, "_publish", lambda *args: IMAGE)
    monkeypatch.setattr(_sandbox_push, "_anonymous", lambda *args: None)
    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "push",
            "local",
            "--to",
            "ghcr.io/example/rex-lane:latest",
            "--name",
            "rex-lane",
            "--size",
            "small",
        ],
    )
    assert result.exit_code == 2
    assert f"--published {IMAGE} --name rex-lane --size small" in result.stderr
    assert "setup conflict" in result.stderr
