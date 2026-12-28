"""Delegate Git access to one repository for a local Docker command or pull request."""

from __future__ import annotations

import csv
import io
import os
import signal
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import typer

from ge_cli import _push
from ge_cli._sandbox_ssh import _cleanup_on_signal, _signals_to_handle

app = typer.Typer(
    help="Use a saved GitHub key for one repository.", no_args_is_help=True
)
pr = typer.Typer(help="Open a pull request.", no_args_is_help=True)
app.add_typer(pr, name="pr")

_MOUNT = "/run/se-github"
_FILE = "SE_GITHUB_GRANT_FILE"
_SourceOption = Annotated[
    UUID | None,
    typer.Option("--source", metavar="UUID", help="Connected repository source_id."),
]
_DockerSecretOption = Annotated[
    str | None, typer.Option("--secret", help="Saved GitHub key.")
]
_HELPER = """#!/bin/sh
[ "$1" = get ] || exit 0
while IFS='=' read -r key value && [ -n "$key" ]; do
    case "$key" in
        protocol) protocol=$value ;;
        host) host=$value ;;
        path) path=$value ;;
    esac
done
[ "$protocol://$host/$path" = "$SE_GITHUB_REMOTE" ] || exit 0
printf 'username=x-access-token\\npassword='
cat "$SE_GITHUB_GRANT_FILE"
"""


@contextmanager
def _errors() -> Iterator[None]:
    """Keep response bodies, credentials and subprocess arguments out of diagnostics."""
    try:
        yield
    except _push.PushRefused as exc:
        typer.echo(f"error: {exc}", err=True)
    except httpx.HTTPStatusError as exc:
        typer.echo(
            f"error: GitHub delegation failed (HTTP {exc.response.status_code}).",
            err=True,
        )
    except httpx.HTTPError:
        typer.echo("error: Cannot reach the GitHub delegation service.", err=True)
    except OSError as exc:
        typer.echo(
            f"error: {exc.strerror or 'Cannot access Docker or the grant files.'}",
            err=True,
        )
    except (ValueError, KeyError, TypeError):
        typer.echo(
            "error: Invalid GitHub delegation response or configuration.", err=True
        )
    else:
        return
    raise typer.Exit(1)


def _check(repo: str, site: str) -> None:
    """Require a repository name and a site safe for both Git and the PR route."""
    if _push.github_repo(f"https://github.com/{repo}.git") != repo:
        raise _push.PushRefused("Use OWNER/REPO.")
    _push.check_url(site)
    parsed = urlsplit(site)
    if parsed.username is not None or parsed.query or parsed.fragment:
        raise _push.PushRefused("Use the site's API bridge URL without credentials.")


@contextmanager
def _grant(
    repo: str,
    secret: str | None,
    write: bool,
    source: UUID | None = None,
) -> Iterator[tuple[str, str]]:
    """Issue a single-repository grant for a saved key or connection and revoke it."""
    login = _push.load_login()
    site = login.page_link("")
    _check(repo, site)
    endpoint = f"{login.url}/github-grants"
    payload = {"repo": repo, "scope": "write" if write else "read"}
    if source is not None:
        payload["source_id"] = str(source)
    else:
        assert secret is not None
        payload["secret"] = secret
    with _cleanup_on_signal() as cleanup, _push.client() as client:
        grant_id = None
        try:
            # Deliver a pending termination only once the grant can be revoked.
            with ExitStack() as issuing:
                if hasattr(signal, "pthread_sigmask"):
                    mask = signal.pthread_sigmask(
                        signal.SIG_BLOCK, _signals_to_handle()
                    )
                    issuing.callback(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
                response = client.post(endpoint, headers=login.headers, json=payload)
                data = response.raise_for_status().json()
                grant_id = UUID(data["grant_id"])
            token = data["token"]
            if not isinstance(token, str) or not token or not token.isprintable():
                raise ValueError
            yield site, token
        finally:
            cleanup()
            if grant_id is not None:
                try:
                    client.delete(
                        f"{endpoint}/{grant_id}", headers=login.headers
                    ).raise_for_status()
                except httpx.HTTPError:
                    typer.echo(
                        "Revocation failed. Turn off GitHub access in Settings.",
                        err=True,
                    )
                    raise


def _environment(site: str, repo: str) -> dict[str, str]:
    """Configure repository access without a grant in the environment."""
    remote = f"{site}/api/github-git/{repo.lower()}.git"
    config = [
        ("credential.helper", ""),
        ("credential.useHttpPath", "true"),
        (f"credential.{remote}.helper", f"{_MOUNT}/helper"),
    ]
    # Git matches prefixes. The helper only answers for the exact relay URL.
    for name in dict.fromkeys((repo, repo.lower())):
        for root in ("https://github.com/", "git@github.com:"):
            for suffix in ("", ".git"):
                config.append((f"url.{remote}.insteadOf", f"{root}{name}{suffix}"))
    env = {
        _FILE: f"{_MOUNT}/grant",
        "SE_GITHUB_SITE": site,
        "SE_GITHUB_REMOTE": remote,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": str(len(config)),
    }
    for index, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def _run_docker(args: list[str], children: ExitStack) -> int:
    """Defer termination until Docker can be signalled, then reap after revocation."""
    handled = _signals_to_handle()
    pending = None
    child = None

    def defer(signum: int, frame: object) -> None:
        """Record the first signal without blocking signals in the child."""
        nonlocal pending
        pending = pending or signum

    try:
        with ExitStack() as launch:
            for sig in handled:
                previous = signal.signal(sig, defer)
                launch.callback(signal.signal, sig, previous)
            try:
                child = subprocess.Popen(args)
            except FileNotFoundError:
                raise _push.PushRefused("Docker executable not found.") from None
        if pending is not None:
            signal.raise_signal(pending)
        return child.wait()
    except SystemExit as exc:
        if child is not None:
            children.callback(child.wait)
            if isinstance(exc.code, int) and exc.code - 128 in handled:
                child.send_signal(exc.code - 128)
        raise


@app.command()
def docker(
    command: Annotated[list[str], typer.Argument(metavar="IMAGE COMMAND...")],
    repo: str = typer.Option(..., "--repo", metavar="OWNER/REPO"),
    source: _SourceOption = None,
    secret: _DockerSecretOption = None,
    push: bool = typer.Option(False, "--push", help="Allow pushes and pull requests."),
) -> None:
    """Run a local Linux container with delegated Git access. Put -- before IMAGE."""
    if len(command) < 2 or command[0].startswith("-"):
        raise typer.BadParameter("Supply -- IMAGE COMMAND...")
    if source is not None and secret is not None:
        raise typer.BadParameter("Use --source or --secret, not both.")
    if source is None and secret is None:
        raise typer.BadParameter("Supply --secret NAME or --source UUID.")
    cache = Path.home() / ".cache" / "general-environments" / "tmp"
    with _errors():
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (
        _errors(),
        ExitStack() as children,
        _grant(repo, secret, push, source=source) as (site, token),
        tempfile.TemporaryDirectory(prefix="se-github-", dir=cache) as directory,
    ):
        folder = Path(directory)
        folder.chmod(0o700)
        grant = folder / "grant"
        grant.touch(mode=0o600)
        grant.write_text(token + "\n")
        helper = folder / "helper"
        helper.write_text(_HELPER)
        helper.chmod(0o700)
        mount = io.StringIO()
        csv.writer(mount).writerow(
            ["type=bind", f"src={directory}", f"dst={_MOUNT}", "readonly"]
        )
        args = [
            "docker",
            "run",
            "--rm",
            "--mount",
            mount.getvalue().rstrip("\r\n"),
        ]
        for key, value in _environment(site, repo).items():
            args.extend(["--env", f"{key}={value}"])
        code = _run_docker([*args, "--", *command], children)
    raise typer.Exit(code if code >= 0 else 128 - code)


@contextmanager
def _pr_grant(repo: str, secret: str, source: UUID | None) -> Iterator[tuple[str, str]]:
    """Prefer an existing mounted grant without reading the host login."""
    if _FILE in os.environ:
        site = os.environ["SE_GITHUB_SITE"]
        _check(repo, site)
        yield site, Path(os.environ[_FILE]).read_text().strip()
    else:
        with _grant(repo, secret, True, source=source) as grant:
            yield grant


@pr.command()
def create(
    ctx: typer.Context,
    repo: str = typer.Option(..., "--repo", metavar="OWNER/REPO"),
    title: str = typer.Option(..., "--title"),
    head: str = typer.Option(..., "--head"),
    base: str = typer.Option(..., "--base"),
    body: str = typer.Option("", "--body"),
    draft: bool = typer.Option(False, "--draft"),
    secret: str = typer.Option(
        "GITHUB", "--secret", help="Saved key to use on the host."
    ),
    source: _SourceOption = None,
) -> None:
    """Open a pull request between two branches in the same repository."""
    secret_from = ctx.get_parameter_source("secret")
    if (
        source is not None
        and secret_from is not None
        and secret_from.name == "COMMANDLINE"
    ):
        raise typer.BadParameter("Use --source or --secret, not both.")
    with (
        _errors(),
        _pr_grant(repo, secret, source) as (site, token),
        _push.client() as client,
    ):
        response = client.post(
            f"{site}/api/github-git/{repo.lower()}/pulls",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "title": title,
                "head": head,
                "base": base,
                "body": body,
                "draft": draft,
            },
        )
        typer.echo(response.raise_for_status().json()["url"])
