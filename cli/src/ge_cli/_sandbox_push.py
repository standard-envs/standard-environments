"""Push a local image and register its digest as a sandbox setup."""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
import socket
import subprocess
from typing import Annotated, Any
from urllib.parse import urlsplit
from urllib.request import parse_http_list, parse_keqv_list

import httpx
import typer

from ge_cli import COMMAND, _push, _sandbox

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# `_` is in this class too, so `my_image` and `a__b` are accepted.
_REFERENCE = re.compile(r"[a-z0-9][a-z0-9._:/-]*")
_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    )
)


#: IPv6 ranges Python calls global that can lead inside a network: NAT64 (refused by
#: `workflow_databases.py` too), IPv4-compatible and site-local.
_PRIVATE_V6 = tuple(
    ipaddress.IPv6Network(net) for net in ("64:ff9b::/96", "::/96", "fec0::/10")
)


class _NeedsCredential(_push.PushRefused):
    """The anonymous check did not pass, and a pull credential would skip it."""


def _repository(reference: str) -> tuple[str, str, str]:
    """Return canonical repository, registry address and registry API path."""
    if not _REFERENCE.fullmatch(reference) or "//" in reference:
        raise _push.PushRefused(
            "Use a registry image reference such as ghcr.io/you/image:tag."
        )
    first, slash, rest = reference.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        authority, path = first, rest
    else:
        authority, path = "docker.io", reference
        if not slash:
            path = "library/" + path
    if not path or any(not part for part in path.split("/")):
        raise _push.PushRefused("Invalid image repository.")
    parsed = urlsplit(f"//{authority}")
    if not parsed.hostname or parsed.username or parsed.password:
        raise _push.PushRefused("Invalid registry host.")
    try:
        port = parsed.port
    except ValueError:
        raise _push.PushRefused("Invalid registry port.") from None
    host = _sandbox._registry_host(parsed.hostname)
    if host == "index.docker.io" and "/" not in path:
        path = "library/" + path
    server = (
        "registry-1.docker.io"
        if host == "index.docker.io" and port is None
        else authority
    )
    canonical = "docker.io" if host == "index.docker.io" and port is None else authority
    return f"{canonical}/{path}", server, path


def _published(value: str) -> tuple[str, str, str, str]:
    """Validate and split a digest-pinned repository reference."""
    repository, separator, digest = value.partition("@")
    if not separator or not _DIGEST.fullmatch(digest):
        raise _push.PushRefused(
            "--published requires REPO@sha256:<64 lowercase hex digits>."
        )
    canonical, server, path = _repository(repository)
    if ":" in path.rsplit("/", 1)[-1]:
        raise _push.PushRefused("--published must name a repository without a tag.")
    return f"{canonical}@{digest}", server, path, digest


def _docker(*args: str) -> str:
    """Run Docker and return its output, or describe its failure."""
    try:
        done = subprocess.run(
            ["docker", *args], text=True, capture_output=True, check=False
        )
    except FileNotFoundError:
        raise _push.PushRefused("Docker is not installed or is not on PATH.") from None
    if done.returncode:
        raise _push.PushRefused(
            f"docker {args[0]} failed: {_sandbox._cell(done.stderr)}"
        )
    return done.stdout


def _publish(local: str, target: str) -> str | None:
    """Push an amd64 image and return the digest Docker reports, if it does."""
    inspect = json.loads(_docker("image", "inspect", local))
    if (
        not inspect
        or inspect[0].get("Os") != "linux"
        or inspect[0].get("Architecture") != "amd64"
    ):
        raise _push.PushRefused("The local image must be linux/amd64.")
    # Review, shown invalid: a pushed index is fine, since the amd64 builder pulls
    # its amd64 image from the same pinned digest.
    _docker("tag", local, target)
    output = _docker("push", target)
    matches = re.findall(r"\bdigest:\s*(sha256:[0-9a-f]{64})\b", output)
    return matches[-1] if matches else None


def _pins(entry: str, image: str) -> bool:
    """Whether a Docker repository digest is *image*; one we cannot parse is not."""
    try:
        return _published(entry)[0] == image
    except _push.PushRefused:
        return False


def _check_pushed(target: str, image: str) -> None:
    """Refuse unless Docker records the pushed digest under the target repository."""
    output = _docker("image", "inspect", "--format", "{{json .RepoDigests}}", target)
    if not any(_pins(entry, image) for entry in json.loads(output) or []):
        raise _push.PushRefused(
            "Docker's repository digests do not contain the pushed digest."
        )


def _not_anonymous(server: str, reason: str, instead: str) -> _push.PushRefused:
    """Refuse for *reason*: save a credential, or *instead* where none can apply."""
    if urlsplit(f"//{server}").port is not None:
        return _push.PushRefused(
            f"{reason}, and registry credentials require a host without a port. "
            f"{instead}"
        )
    return _NeedsCredential(
        f"{reason}. Save a pull credential with "
        f"`{COMMAND} sandbox secret set-registry` first."
    )


def _check_hop(request: httpx.Request, server: str) -> None:
    """Refuse a hop off the named registry unless it is HTTPS to a public address.
    `address_is_public` in ge_core, which we cannot import, plus `_PRIVATE_V6`."""
    # Review, shown invalid: pinning the checked address needs a direct connection,
    # which proxy-only networks refuse. TLS already stops DNS rebinding: a server
    # reached under a rebound name failed the hostname check (2026-12-28). Accepted
    # gap: a proxy that resolves a public name to an internal host.
    url = request.url
    if url.scheme == "https":
        if url.netloc == httpx.URL(f"https://{server}").netloc:
            return
        try:
            records = socket.getaddrinfo(
                url.host, url.port or 443, type=socket.SOCK_STREAM
            )
        except socket.gaierror:
            raise _not_anonymous(
                server,
                "The registry sent the anonymous check to "
                f"{_sandbox._cell(url.host)}, which does not resolve here",
                "Retry where that name resolves.",
            ) from None
        found = [ipaddress.ip_address(str(record[4][0])) for record in records]
        if all(
            address.is_global
            and not address.is_multicast
            and not any(address in net for net in _PRIVATE_V6)
            for address in found
        ):
            return
    raise _push.PushRefused(
        f"The registry sent the anonymous check to {_sandbox._cell(url.host)}, "
        "which is not a public HTTPS address."
    )


def _token_endpoint(realm: str) -> httpx.URL:
    """The HTTPS address a Bearer challenge names."""
    try:
        endpoint = httpx.URL(realm)
    except httpx.InvalidURL:
        endpoint = httpx.URL("")
    if endpoint.scheme != "https" or not endpoint.host:
        raise _push.PushRefused(
            "The registry supplied an invalid anonymous token endpoint."
        )
    return endpoint


def _token(response: httpx.Response) -> str | None:
    """The anonymous token in a registry's answer, or `None` when it gives none."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        token = body.get("token") or body.get("access_token")
        if not token or isinstance(token, str):
            return token or None
    raise _push.PushRefused("The registry returned an invalid anonymous token.")


def _anonymous(server: str, path: str, digest: str) -> None:
    """Verify an OCI manifest is anonymously readable, including Bearer challenges."""
    url = httpx.URL(f"https://{server}/v2/{path}/manifests/{digest}")
    # Hooks run on every redirect too.
    hooks = {"request": [lambda request: _check_hop(request, server)]}
    with httpx.Client(follow_redirects=True, event_hooks=hooks) as client:
        response = client.head(url, headers={"Accept": _ACCEPT})
        challenge = response.headers.get("www-authenticate", "")
        if response.status_code == 401 and challenge.lower().startswith("bearer "):
            params = parse_keqv_list(parse_http_list(challenge[7:]))
            endpoint = _token_endpoint(params.pop("realm", ""))
            token_response = client.get(endpoint, params=params)
            if token_response.is_success:
                token = _token(token_response)
                if token:
                    response = client.head(
                        url,
                        headers={"Accept": _ACCEPT, "Authorization": f"Bearer {token}"},
                    )
            else:
                response = token_response
        # Review, shown invalid: a 404 is a missing image. Docker Hub, ghcr.io, GitLab,
        # Quay, Google and ECR answered 401 or 403 for a hidden one (2026-12-28).
        if response.status_code in (401, 403):
            raise _not_anonymous(
                server,
                "The image is not anonymously readable",
                "Allow anonymous pulls first.",
            )
        if not response.is_success:
            raise _push.PushRefused(
                "Anonymous registry manifest check failed: "
                f"HTTP {response.status_code}."
            )


def _credential(
    name: str, server: str, org: str | None, *, login: Any, client: Any
) -> None:
    """Check the build credential using the server's organization-first rule."""
    if urlsplit(f"//{server}").port is not None:
        raise _push.PushRefused("Registry credentials require a host without a port.")
    preview = _sandbox._preview(org, login=login, client=client)
    me = _push.whoami(login, client)
    owner = f"org_member:{org}" if org else f"user:{me}"
    personal = f"user:{me}"
    entries = [
        e
        for e in preview["entries"]
        if e["source"] == "sandbox"
        and e["kind"] == "registry"
        and e["name"] == name
        and e["owner_key"] in (owner, personal)
    ]
    entry = min(entries, key=lambda e: e["owner_key"] != owner, default=None)
    host = _sandbox._registry_host(urlsplit(f"//{server}").hostname or "")
    if entry is None or host not in {
        _sandbox._registry_host(h) for h in entry["hosts"]
    }:
        raise _push.PushRefused(
            f"Registry credential {_sandbox._cell(name)} does not cover {host}."
        )
    if org and entry["owner_key"] == personal:
        typer.echo(
            f"{_sandbox._cell(name)}: this shared setup names your personal registry "
            "credential for builds you start.",
            err=True,
        )
        if not _sandbox._is_tty():
            raise _push.PushRefused(
                "Cannot confirm your personal registry credential without a terminal."
            )
        if not _sandbox._confirm("Use your personal registry credential?"):
            raise _push.PushRefused("Nothing was registered.")


def _retry(
    image: str,
    name: str,
    *,
    size: str | None,
    org: str | None,
    registry_secret: str | None,
    as_json: bool,
) -> str:
    """The command that registers *image* without pushing it again."""
    command = [COMMAND, "sandbox", "push", "--published", image, "--name", name]
    for flag, value in (
        ("--size", size),
        ("--org", org),
        ("--registry-secret", registry_secret),
    ):
        if value:
            command.extend((flag, value))
    if as_json:
        command.append("--json")
    return shlex.join(command)


def push(
    name: Annotated[str, typer.Option("--name", help="Setup name.")],
    local_image: Annotated[
        str | None, typer.Argument(help="Local image to push.")
    ] = None,
    to: Annotated[str | None, typer.Option("--to", help="Registry image tag.")] = None,
    size: Annotated[
        str | None, typer.Option("--size", help="Size for a new setup.")
    ] = None,
    registry_secret: Annotated[str | None, typer.Option("--registry-secret")] = None,
    published: Annotated[
        str | None, typer.Option("--published", help="Already-pushed digest.")
    ] = None,
    org: Annotated[str | None, typer.Option("--org", help="Organization id.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Push an image or register a published digest as a sandbox setup."""
    with _sandbox._errors():
        organization = _sandbox._organization(org)
        if (published is not None and (local_image is not None or to is not None)) or (
            published is None and (not local_image or not to)
        ):
            raise _push.PushRefused(
                "Use LOCAL_IMAGE --to TAG, or --published REPO@sha256:DIGEST."
            )
        if size is not None and size not in _sandbox._SIZES:
            raise _push.PushRefused(
                "--size must be one of " + ", ".join(_sandbox._SIZES)
            )
        if published is not None:
            image, server, path, digest = _published(published)
        else:
            assert to is not None
            tagless = to.rsplit(":", 1)[0] if ":" in to.rsplit("/", 1)[-1] else to
            repository, server, path = _repository(tagless)
        login = _push.load_login()
        with _push.client() as client:
            rows = _sandbox.request(
                "GET", "/sandbox-setups", login=login, client=client
            )
            matches = [
                r
                for r in rows
                if r["name"] == name and r["organization_id"] == organization
            ]
            if len(matches) > 1:
                raise _push.PushRefused(
                    "Several setups have this name in the selected workspace."
                )
            if not matches and size is None:
                raise _push.PushRefused("A new setup requires --size.")
            if registry_secret:
                _credential(
                    registry_secret, server, organization, login=login, client=client
                )
            if published is None:
                assert local_image is not None and to is not None
                digest = _publish(local_image, to) or ""
                image = f"{repository}@{digest or 'sha256:DIGEST'}"
            # The image is in the registry from here, so every failure says how to
            # register it without another push.
            try:
                if to is not None:
                    if not digest:
                        raise _push.PushRefused(
                            "Docker did not report the pushed digest. Find it in the "
                            "registry and use it in place of DIGEST."
                        )
                    _check_pushed(to, image)
                if not registry_secret:
                    _anonymous(server, path, digest)
                body: dict[str, Any] = {
                    "name": name,
                    "image": image,
                    "registry_secret": registry_secret,
                }
                if organization:
                    body["organization_id"] = organization
                if size is not None:
                    body["size"] = size
                # Review, shown invalid: the server's setup list requires a revision.
                if matches:
                    body["expected_revision_id"] = matches[0]["revision"]["revision_id"]
                result = _sandbox.request(
                    "POST",
                    "/sandbox-setups/from-image",
                    login=login,
                    client=client,
                    json=body,
                )
            except Exception as exc:
                unsaved = isinstance(exc, _NeedsCredential)
                if published is None or unsaved:
                    retry = _retry(
                        image,
                        name,
                        size=size,
                        org=organization,
                        registry_secret="NAME" if unsaved else registry_secret,
                        as_json=as_json,
                    )
                    lead = "Image was pushed; retry" if published is None else "Retry"
                    how = " with a pull credential" if unsaved else ""
                    typer.echo(f"{lead} registration{how}: {retry}", err=True)
                raise
        if as_json:
            typer.echo(json.dumps({**result, "image": image}, indent=2))
            typer.echo("Build this setup before launching.", err=True)
        else:
            typer.echo(
                f"Setup {_sandbox._cell(name)}, "
                f"revision {_sandbox._cell(result['number'])}\n"
                f"Image {image}\nBuild this setup before launching."
            )
