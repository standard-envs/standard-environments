"""CLI registration of published sandbox images."""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner, Result

from ge_cli import _push, _sandbox, _sandbox_push
from ge_cli.main import app

DIGEST = "sha256:" + "a" * 64
IMAGE = f"ghcr.io/example/rex-lane@{DIGEST}"
ORG = "99999999-9999-4999-8999-999999999999"
LOCAL = ["local", "--to", "ghcr.io/example/rex-lane:latest"]


def _push_cli(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    *,
    output: str = f"latest: digest: {DIGEST} size: 123",
    digests: tuple[str, ...] = (IMAGE,),
    manifest: int = 200,
    register: Exception | None = None,
) -> tuple[Result, list[dict]]:
    """Run `se sandbox push` on fake Docker, registry and API; return what it saved."""
    saved: list[dict] = []

    def docker(*call: str) -> str:
        """Push a local amd64 image and report *output* and *digests*."""
        if call[0] == "push":
            return output
        if "--format" in call:
            return json.dumps(digests)
        return '[{"Os":"linux","Architecture":"amd64"}]' if call[0] == "image" else ""

    def request(method: str, path: str, **kwargs: Any) -> object:
        """List no setups, then save or refuse the registration."""
        if method == "GET":
            return []
        if register is not None:
            raise register
        saved.append(kwargs["json"])
        return {"setup_id": "setup", "revision_id": "revision", "number": 1}

    original = httpx.Client
    monkeypatch.setattr(_sandbox_push, "_docker", docker)
    monkeypatch.setattr(_sandbox, "request", request)
    monkeypatch.setattr(_push, "load_login", lambda: object())
    monkeypatch.setattr(_push, "client", lambda: nullcontext(object()))
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: original(
            transport=httpx.MockTransport(lambda request: httpx.Response(manifest))
        ),
    )
    command = ["sandbox", "push", *args, "--name", "rex-lane", "--size", "small"]
    return CliRunner().invoke(app, command), saved


def _retries(result: Result) -> list[str]:
    """Every registration command the CLI told the user to run."""
    return re.findall(r"se sandbox push .*", result.stderr)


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


def test_push_tags_the_local_image_and_captures_the_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An amd64 image is tagged and pushed, and Docker's digest is returned."""
    calls: list[tuple[str, ...]] = []

    def docker(*args: str) -> str:
        """Answer each Docker invocation as a local amd64 image."""
        calls.append(args)
        if args[0] == "push":
            return f"latest: digest: {DIGEST} size: 123"
        return '[{"Os":"linux","Architecture":"amd64"}]'

    monkeypatch.setattr(_sandbox_push, "_docker", docker)
    assert (
        _sandbox_push._publish("local:latest", "ghcr.io/example/rex-lane:latest")
        == DIGEST
    )
    assert calls == [
        ("image", "inspect", "local:latest"),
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


def test_push_ignores_digests_of_other_repositories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Docker reference we cannot parse does not hide the pushed one."""
    other = f"[2001:db8::1]:5000/example/other@{DIGEST}"
    result, saved = _push_cli(monkeypatch, LOCAL, digests=(other, IMAGE))
    assert result.exit_code == 0, result.output
    assert [body["image"] for body in saved] == [IMAGE]


@pytest.mark.parametrize(
    "digests",
    [
        (f"ghcr.io/example/other@{DIGEST}",),
        ("ghcr.io/example/rex-lane@sha256:" + "b" * 64,),
        (f"[2001:db8::1]:5000/example/rex-lane@{DIGEST}",),
        (),
    ],
)
def test_push_requires_the_target_repository_and_digest(
    monkeypatch: pytest.MonkeyPatch, digests: tuple[str, ...]
) -> None:
    """Without the pushed digest nothing is saved, and the push is not lost."""
    result, saved = _push_cli(monkeypatch, LOCAL, digests=digests)
    assert result.exit_code == 2
    assert "do not contain the pushed digest" in result.stderr
    assert "Image was pushed" in result.stderr
    assert _retries(result) == [
        f"se sandbox push --published {IMAGE} --name rex-lane --size small"
    ]
    assert saved == []


def test_push_without_a_reported_digest_names_the_missing_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A push that prints no digest says so and leaves only the digest to fill in."""
    result, saved = _push_cli(monkeypatch, LOCAL, output="latest: pushed")
    assert result.exit_code == 2
    assert "Image was pushed" in result.stderr
    assert "Docker did not report" in result.stderr
    assert _retries(result) == [
        "se sandbox push --published ghcr.io/example/rex-lane@sha256:DIGEST"
        " --name rex-lane --size small"
    ]
    assert saved == []


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    ("source", "pushed"), [(LOCAL, True), (["--published", IMAGE], False)]
)
def test_denied_anonymous_pull_gives_one_retry_with_a_credential(
    monkeypatch: pytest.MonkeyPatch, status: int, source: list[str], pushed: bool
) -> None:
    """The only retry adds a credential, and claims a push only after one."""
    result, saved = _push_cli(
        monkeypatch, [*source, "--org", ORG, "--json"], manifest=status
    )
    assert result.exit_code == 2
    assert "not anonymously readable" in result.stderr
    assert "sandbox secret set-registry" in result.stderr
    assert _retries(result) == [
        f"se sandbox push --published {IMAGE} --name rex-lane --size small"
        f" --org {ORG} --registry-secret NAME --json"
    ]
    assert ("Image was pushed" in result.stderr) is pushed
    assert saved == []


def test_denied_registry_with_a_port_is_not_offered_a_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A credential cannot cover a port, so the retry does not name one."""
    image = f"registry.example:5000/rex-lane@{DIGEST}"
    result, saved = _push_cli(
        monkeypatch,
        ["local", "--to", "registry.example:5000/rex-lane:latest"],
        digests=(image,),
        manifest=401,
    )
    assert result.exit_code == 2
    assert "without a port" in result.stderr
    assert _retries(result) == [
        f"se sandbox push --published {image} --name rex-lane --size small"
    ]
    assert saved == []


def test_published_failure_other_than_denial_claims_no_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user's own `--published` command needs no retry when a check fails."""
    result, saved = _push_cli(monkeypatch, ["--published", IMAGE], manifest=503)
    assert result.exit_code == 2
    assert "HTTP 503" in result.stderr
    assert "Image was pushed" not in result.stderr
    assert _retries(result) == []
    assert saved == []


def test_anonymous_check_exchanges_a_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Bearer challenge is exchanged for an anonymous token."""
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
    _sandbox_push._anonymous("ghcr.io", "example/rex-lane", DIGEST)
    assert seen == [("HEAD", None), ("GET", None), ("HEAD", "Bearer anonymous-token")]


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


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (_sandbox.Refused("setup conflict", 409), 2),
        (_sandbox.CreditRefused("no credit", 402), 3),
        (httpx.ConnectError("connection lost"), 2),
    ],
)
def test_registration_failure_keeps_the_supplied_flags(
    monkeypatch: pytest.MonkeyPatch, error: Exception, code: int
) -> None:
    """A failed save prints a retry with the same flags and the server's reason."""
    monkeypatch.setattr(_sandbox_push, "_credential", lambda *args, **kwargs: None)
    result, _ = _push_cli(
        monkeypatch,
        [*LOCAL, "--org", ORG, "--registry-secret", "PULL"],
        register=error,
    )
    assert result.exit_code == code
    assert "Image was pushed" in result.stderr
    assert _retries(result) == [
        f"se sandbox push --published {IMAGE} --name rex-lane --size small"
        f" --org {ORG} --registry-secret PULL"
    ]
    assert str(error) in result.stderr
