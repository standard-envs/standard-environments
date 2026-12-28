"""CLI registration of published sandbox images."""

from __future__ import annotations

import json
import re
import socket
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner, Result

from ge_cli import _push, _sandbox, _sandbox_push
from ge_cli.main import app
from ge_core.models.self_hosted import address_is_public

DIGEST = "sha256:" + "a" * 64
IMAGE = f"ghcr.io/example/rex-lane@{DIGEST}"
ORG = "99999999-9999-4999-8999-999999999999"
LOCAL = ["local", "--to", "ghcr.io/example/rex-lane:latest"]
ADDRESSES = {
    "auth.example": ["8.8.8.8"],
    "cdn.example": ["8.8.4.4"],
    "internal.example": ["10.0.0.5"],
    "mixed.example": ["8.8.8.8", "10.0.0.5"],
    "nat64.example": ["64:ff9b::a00:4"],
    "compatible.example": ["::10.0.0.4"],
    "site.example": ["fec0::1"],
    "registry.example": ["10.0.0.6"],
}


@pytest.fixture(autouse=True)
def _dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve only the names above, and IP literals to themselves."""

    def resolve(host: str, port: int, **kwargs: Any) -> list[tuple]:
        """Answer in the shape `socket.getaddrinfo` does."""
        literal = [host] if re.fullmatch(r"[0-9.]+|.*:.*", host) else None
        found = literal or ADDRESSES.get(host)
        if found is None:
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in found]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


def _challenge(realm: str) -> httpx.Response:
    """A registry's 401 that names *realm* as its token endpoint."""
    return httpx.Response(401, headers={"WWW-Authenticate": f'Bearer realm="{realm}"'})


def _push_cli(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    *,
    output: str = f"latest: digest: {DIGEST} size: 123",
    digests: tuple[str, ...] = (IMAGE,),
    manifest: int = 200,
    registry: Callable[[httpx.Request], httpx.Response] | None = None,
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
            transport=httpx.MockTransport(
                registry or (lambda request: httpx.Response(manifest))
            ),
            **kwargs,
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
        lambda **kwargs: original(transport=httpx.MockTransport(registry), **kwargs),
    )
    _sandbox_push._anonymous("ghcr.io", "example/rex-lane", DIGEST)
    assert seen == [("HEAD", None), ("GET", None), ("HEAD", "Bearer anonymous-token")]


@pytest.mark.parametrize(
    ("realm", "location"),
    [
        ("https://internal.example/token", None),
        ("https://mixed.example/token", None),
        ("https://127.0.0.1/token", None),
        ("https://[::1]/token", None),
        ("https://nat64.example/token", None),
        ("https://compatible.example/token", None),
        ("https://site.example/token", None),
        ("https://auth.example/token", "https://nat64.example/secret"),
        (None, "https://nat64.example/v2/"),
        ("https://auth.example/token", "http://auth.example/plain"),
        ("https://auth.example/token", "http://127.0.0.1:8080/secret"),
        ("https://auth.example/token", "https://169.254.169.254/latest"),
        ("https://auth.example/token", "https://internal.example/secret"),
        (None, "https://internal.example/v2/"),
    ],
)
def test_registry_cannot_send_the_check_to_a_private_address(
    monkeypatch: pytest.MonkeyPatch, realm: str | None, location: str | None
) -> None:
    """No token endpoint or redirect reaches a private or plain-HTTP address."""
    seen: list[str] = []

    def registry(request: httpx.Request) -> httpx.Response:
        """Point the check at *realm*, then at *location*; both give a token."""
        seen.append(str(request.url.copy_with(query=None)))
        if request.url.host == "ghcr.io":
            assert "authorization" not in request.headers
            if realm is not None:
                return _challenge(realm)
        if location is not None and request.url != location:
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(200, json={"token": "internal"})

    result, saved = _push_cli(monkeypatch, LOCAL, registry=registry)
    assert result.exit_code == 2, result.output
    assert "The registry sent the anonymous check to" in result.stderr
    assert (location or realm) not in seen
    assert len(_retries(result)) == 1
    assert saved == []


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("8.8.8.8", True),
        ("2606:4700:4700::1111", True),
        ("10.0.0.5", False),
        ("100.64.0.1", False),
        ("169.254.169.254", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("fd00::1", False),
        ("::ffff:127.0.0.1", False),
    ],
)
def test_hop_addresses_follow_the_shared_public_rule(
    monkeypatch: pytest.MonkeyPatch, address: str, public: bool
) -> None:
    """The CLI cannot import ge_core, so both rules must agree on these."""
    monkeypatch.setitem(ADDRESSES, "auth.example", [address])
    allowed = True
    try:
        _sandbox_push._check_hop(
            httpx.Request("GET", "https://auth.example/t"), "ghcr.io"
        )
    except _push.PushRefused:
        allowed = False
    assert allowed is public
    assert address_is_public(address) is public


@pytest.mark.parametrize(
    ("image", "realm"),
    [
        (f"registry.example:5000/rex-lane@{DIGEST}", "https://registry.example:5000/t"),
        (IMAGE, "https://ghcr.io/token"),
    ],
)
def test_check_allows_the_named_registry_to_issue_its_own_token(
    monkeypatch: pytest.MonkeyPatch, image: str, realm: str
) -> None:
    """The host the user named may be private, or resolve only at a proxy."""

    def registry(request: httpx.Request) -> httpx.Response:
        """Exchange a token at *realm* for the manifest."""
        if request.method == "GET":
            return httpx.Response(200, json={"token": "anonymous-token"})
        if "authorization" in request.headers:
            return httpx.Response(200)
        return _challenge(realm)

    result, saved = _push_cli(monkeypatch, ["--published", image], registry=registry)
    assert result.exit_code == 0, result.output
    assert [body["image"] for body in saved] == [image]


@pytest.mark.parametrize(
    ("source", "image", "lead", "secret"),
    [
        (LOCAL, IMAGE, "Image was pushed; retry", " --registry-secret NAME"),
        (["--published", IMAGE], IMAGE, "Retry", " --registry-secret NAME"),
        (
            ["local", "--to", "registry.example:443/rex-lane:latest"],
            f"registry.example:443/rex-lane@{DIGEST}",
            "Image was pushed; retry",
            "",
        ),
    ],
)
@pytest.mark.parametrize("redirect", [False, True])
def test_unresolved_host_is_refused_with_a_retry_that_can_work(
    monkeypatch: pytest.MonkeyPatch,
    source: list[str],
    image: str,
    lead: str,
    secret: str,
    redirect: bool,
) -> None:
    """A name only a proxy might resolve is never asked for a token."""
    seen: list[str] = []

    def registry(request: httpx.Request) -> httpx.Response:
        """Send the check to a name that does not resolve here."""
        seen.append(request.url.host)
        if redirect:
            return httpx.Response(307, headers={"Location": "https://proxied.example"})
        return _challenge("https://proxied.example/token")

    result, saved = _push_cli(monkeypatch, source, digests=(image,), registry=registry)
    assert result.exit_code == 2, result.output
    assert "proxied.example" not in seen
    assert "proxied.example, which does not resolve here" in result.stderr
    assert f"{lead} registration" in result.stderr
    assert _retries(result) == [
        f"se sandbox push --published {image} --name rex-lane --size small{secret}"
    ]
    assert saved == []


def test_check_follows_a_redirect_to_a_public_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """registry.k8s.io answers a manifest HEAD with a redirect to another host."""

    def registry(request: httpx.Request) -> httpx.Response:
        """Serve the manifest from a second public host."""
        if request.url.host == "cdn.example":
            return httpx.Response(200)
        return httpx.Response(307, headers={"Location": "https://cdn.example/m"})

    result, saved = _push_cli(monkeypatch, ["--published", IMAGE], registry=registry)
    assert result.exit_code == 0, result.output
    assert [body["image"] for body in saved] == [IMAGE]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json=["token"]),
        httpx.Response(200, json="token"),
        httpx.Response(200, json={"token": ["not text"]}),
        httpx.Response(200, text="not JSON"),
    ],
)
def test_malformed_token_answer_is_refused_with_a_retry(
    monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    """A token answer of the wrong shape is a refusal, not a traceback."""
    result, saved = _push_cli(
        monkeypatch,
        LOCAL,
        registry=lambda request: (
            answer if request.method == "GET" else _challenge("https://auth.example/t")
        ),
    )
    assert result.exit_code == 2, result.output
    assert "invalid anonymous token" in result.stderr
    assert len(_retries(result)) == 1
    assert saved == []


@pytest.mark.parametrize(
    "realm", ["https://auth.example:abc/t", "https://auth.example/\x7f", "https:///t"]
)
def test_malformed_token_endpoint_is_refused_with_a_retry(
    monkeypatch: pytest.MonkeyPatch, realm: str
) -> None:
    """A token endpoint that is not a URL is a refusal, not a traceback."""
    result, saved = _push_cli(
        monkeypatch, LOCAL, registry=lambda request: _challenge(realm)
    )
    assert result.exit_code == 2, result.output
    assert "invalid anonymous token endpoint" in result.stderr
    assert len(_retries(result)) == 1
    assert saved == []


def test_unexpected_error_after_a_push_still_prints_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error the CLI does not handle is raised, after the retry is printed."""
    error = RuntimeError("unexpected")
    result, _ = _push_cli(monkeypatch, LOCAL, register=error)
    assert result.exception is error
    assert _retries(result) == [
        f"se sandbox push --published {IMAGE} --name rex-lane --size small"
    ]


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
