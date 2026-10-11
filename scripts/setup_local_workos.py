"""Configure public-client WorkOS auth in one checkout without displaying secrets."""

from __future__ import annotations

import argparse
import getpass
import io
import os
import re
import secrets
import stat
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from dotenv.parser import parse_stream

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCAL_COOKIE_MAX_AGE = 28800
NEXT_DEV_ENV_FILES = (".env.development.local", ".env.development", ".env")


def workos_issuer(client_id: str) -> str:
    """Match the client-specific issuer configured on the hosted development app."""
    return f"https://api.workos.com/user_management/{client_id}"


class SetupError(Exception):
    """A setup refusal whose message contains no configuration values."""


def read_env(
    path: Path, *, required: bool = False, case_insensitive: bool = False
) -> tuple[str, dict[str, str]]:
    """Read a regular env file, rejecting malformed or duplicate assignments."""
    if (
        path.parent.is_symlink()
        or path.is_symlink()
        or (path.exists() and not path.is_file())
    ):
        raise SetupError(f"{path.name} must be a regular file, not a symlink")
    if not path.exists():
        if required:
            raise SetupError(f"Create {path.name} with owner-supplied settings first")
        return "", {}
    source = path.read_text()
    values: dict[str, str] = {}
    seen: set[str] = set()
    for binding in parse_stream(io.StringIO(source)):
        if binding.error:
            raise SetupError(f"Malformed {path.name}; repair it before setup")
        if binding.key is not None:
            canonical = binding.key.upper() if case_insensitive else binding.key
            if canonical in seen:
                raise SetupError(f"Duplicate setting in {path.name}; repair it first")
            seen.add(canonical)
            if (
                case_insensitive
                and canonical.startswith("GE_")
                and binding.key != canonical
            ):
                raise SetupError("Use uppercase GE setting names in .env")
            values[binding.key] = binding.value or ""
    return source, values


def origin(value: str) -> str:
    """Accept HTTP IPv4 loopback origins matching the documented local binds."""
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise SetupError("Use an HTTP loopback origin with a valid port") from None
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"localhost", "127.0.0.1"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or "?" in value
        or "#" in value
        or port == 0
    ):
        raise SetupError("Use an HTTP loopback origin without a path or credentials")
    hostname = parsed.hostname
    return f"http://{hostname}" + (f":{port}" if port not in {None, 80} else "")


def assignment(key: str, value: str) -> str:
    """Quote one assignment using dotenv's single-quoted value grammar."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"{key}='{escaped}'\n"


def render(source: str, updates: dict[str, str]) -> str:
    """Replace selected assignments while preserving unrelated env text."""
    remaining = updates.copy()
    parts = []
    for binding in parse_stream(io.StringIO(source)):
        if binding.key in remaining:
            key = binding.key
            assert key is not None
            parts.append(assignment(key, remaining.pop(key)))
        else:
            parts.append(binding.original.string)
    body = "".join(parts)
    if body and not body.endswith("\n"):
        body += "\n"
    for key, value in remaining.items():
        body += assignment(key, value)
    return body


def stage(path: Path, source: str) -> Path:
    """Stage private contents beside their destination for atomic replacement."""
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, prefix=".env.bak-workos-", delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(source)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink()
            raise
    return temporary


def write_pair(files: list[tuple[Path, str, str]]) -> None:
    """Stage both files and restore unchanged earlier replacements if a write fails."""
    staged: list[tuple[Path, Path]] = []
    replaced: list[tuple[Path, str, int | None, str]] = []
    try:
        for path, source, _ in files:
            staged.append((path, stage(path, source)))
        for (path, temporary), (_, written, previous) in zip(
            staged, files, strict=True
        ):
            old_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
            if (
                path.is_symlink()
                or (path.read_text() if path.exists() else "") != previous
            ):
                raise SetupError("Env files changed during setup; retry")
            os.replace(temporary, path)
            replaced.append((path, previous, old_mode, written))
    except BaseException:
        for path, previous, old_mode, written in reversed(replaced):
            if path.is_symlink() or not path.is_file() or path.read_text() != written:
                continue
            if old_mode is None:
                path.unlink()
            else:
                rollback = stage(path, previous)
                try:
                    os.chmod(rollback, old_mode)
                    os.replace(rollback, path)
                finally:
                    rollback.unlink(missing_ok=True)
        raise
    finally:
        for _, temporary in staged:
            temporary.unlink(missing_ok=True)


def validate_pair(
    root: dict[str, str], web: dict[str, str], *, owner_api_key: bool = False
) -> None:
    """Validate the local auth contract without making a WorkOS request."""
    validate_setting_names(root, web, os.environ)
    if any(
        name.upper() == "GE_IDENTITY"
        for values in (root, web, os.environ)
        for name in values
    ):
        raise SetupError("Unset aggregate GE_IDENTITY and use uppercase leaf settings")
    if any(
        "GE_IDENTITY__OIDC_AUDIENCE" in values for values in (root, web, os.environ)
    ):
        raise SetupError(
            "Unset GE_IDENTITY__OIDC_AUDIENCE for this staging application"
        )
    for values in (root, web):
        if values.get("GE_ENVIRONMENT_NAME", "local") != "local":
            raise SetupError("Only GE_ENVIRONMENT_NAME=local is supported")
        if values.get("GE_IDENTITY__BACKEND") != "oidc":
            raise SetupError("Both env files must select oidc")
    client = root.get("GE_IDENTITY__WORKOS_CLIENT_ID", "")
    if not re.fullmatch(r"client_[A-Za-z0-9]+", client):
        raise SetupError("Supply the owner-provided WorkOS client ID")
    if web.get("WORKOS_CLIENT_ID") != client:
        raise SetupError("Backend and web WorkOS client IDs must match")
    if root.get("GE_IDENTITY__OIDC_ISSUER") != workos_issuer(client):
        raise SetupError(
            "WorkOS issuer must match the application's client-specific issuer"
        )
    if not root.get("GE_API_DATABASE_URL"):
        raise SetupError("Configure GE_API_DATABASE_URL before WorkOS setup")
    if "${" in root["GE_API_DATABASE_URL"]:
        raise SetupError("Use a literal GE_API_DATABASE_URL without interpolation")
    if owner_api_key:
        if not re.fullmatch(r"sk_test_[A-Za-z0-9_-]+", web.get("WORKOS_API_KEY", "")):
            raise SetupError("Supply the owner's WorkOS staging API key")
        if (
            root.get("WORKOS_API_KEY")
            and root["WORKOS_API_KEY"] != web["WORKOS_API_KEY"]
        ):
            raise SetupError(
                "Backend WorkOS key must match the owner's staging web key"
            )
    elif any(values.get("WORKOS_API_KEY") for values in (root, web, os.environ)):
        raise SetupError("Remove WORKOS_API_KEY for public client setup")
    if len(web.get("WORKOS_COOKIE_PASSWORD", "")) < 32:
        raise SetupError("WORKOS_COOKIE_PASSWORD must contain at least 32 characters")
    if not re.fullmatch(r"[A-Za-z0-9_+/=-]+", web["WORKOS_COOKIE_PASSWORD"]):
        raise SetupError("Use a literal base64 or URL-safe WORKOS_COOKIE_PASSWORD")
    cookie_age = web.get("WORKOS_COOKIE_MAX_AGE", "")
    if not re.fullmatch(r"[0-9]{1,5}", cookie_age) or not (
        1 <= int(cookie_age) <= LOCAL_COOKIE_MAX_AGE
    ):
        raise SetupError("WORKOS_COOKIE_MAX_AGE must be 1..28800 seconds")
    web_origin = origin(web.get("GE_WEB_ORIGIN", ""))
    api_origin = origin(web.get("GE_API_INTERNAL_URL", ""))
    if (urlsplit(api_origin).port or 80) == (urlsplit(web_origin).port or 80):
        raise SetupError("API and web must use distinct local server ports")
    if urlsplit(api_origin).hostname != "127.0.0.1":
        raise SetupError("Use an explicit IPv4 API origin at 127.0.0.1")
    if web.get("NEXT_PUBLIC_WORKOS_REDIRECT_URI") != web_origin + "/auth/callback":
        raise SetupError("Callback must match GE_WEB_ORIGIN plus /auth/callback")
    for values in (root, web):
        for key, value in values.items():
            if key in os.environ and os.environ[key] != value:
                raise SetupError(f"Unset the exported {key} override before setup")


def validate_setting_names(*sources: Mapping[str, str]) -> None:
    """Require canonical managed names before Python or Next resolves aliases."""
    for values in sources:
        for name in values:
            canonical = name.upper()
            if name != canonical and (
                canonical == "GE_ENVIRONMENT_NAME"
                or canonical.startswith(
                    ("GE_API_", "GE_IDENTITY__", "WORKOS_", "NEXT_PUBLIC_WORKOS_")
                )
            ):
                raise SetupError("Unset case-variant settings; use uppercase names")


def configure(args: argparse.Namespace) -> None:
    """Check existing configuration or install the local WorkOS auth settings."""
    root_path, web_path = REPO_ROOT / ".env", REPO_ROOT / "web/.env.local"
    for name in NEXT_DEV_ENV_FILES:
        alternate = web_path.parent / name
        if alternate.exists() or alternate.is_symlink():
            raise SetupError(
                f"Consolidate alternate Next dev file web/{name} into web/.env.local"
            )
    root_source, root = read_env(root_path, required=True, case_insensitive=True)
    web_source, web = read_env(web_path, required=args.check)
    validate_setting_names(root, web, os.environ)
    for values in (root, web):
        if values.get("GE_ENVIRONMENT_NAME", "local") != "local":
            raise SetupError("Only GE_ENVIRONMENT_NAME=local is supported")
    if not args.owner_api_key:
        if args.key_file:
            raise SetupError("Key files require explicit --owner-api-key opt-in")
        if any(values.get("WORKOS_API_KEY") for values in (root, web, os.environ)):
            raise SetupError("Remove WORKOS_API_KEY for public client setup")
    if args.check:
        validate_pair(root, web, owner_api_key=args.owner_api_key)
        for path in (root_path, web_path):
            if stat.S_IMODE(path.stat().st_mode) != 0o600:
                raise SetupError(f"Set {path.name} permissions to 0600")
        print("Local WorkOS config is consistent; values are hidden.")
        return
    if not args.client_id:
        raise SetupError("Pass --client-id with the owner's existing staging client ID")
    for values, key in (
        (root, "GE_IDENTITY__WORKOS_CLIENT_ID"),
        (web, "WORKOS_CLIENT_ID"),
    ):
        if values.get(key) and values[key] != args.client_id:
            raise SetupError("Existing WorkOS client differs; use the same application")
    expected_issuer = workos_issuer(args.client_id)
    if (
        root.get("GE_IDENTITY__OIDC_ISSUER")
        and root["GE_IDENTITY__OIDC_ISSUER"] != expected_issuer
    ):
        raise SetupError(
            "Existing WorkOS issuer differs; keep the hosted identity namespace"
        )
    api_key = ""
    if args.owner_api_key:
        # Shared staging keys are owner-only.
        # File permissions do not limit WorkOS authority.
        if args.key_file:
            key_path = args.key_file
            mode = key_path.lstat().st_mode
            if (
                not stat.S_ISREG(mode)
                or stat.S_IMODE(mode) & 0o077
                or key_path.stat().st_uid != os.getuid()
            ):
                raise SetupError("Key file must be a private regular file (0600)")
            api_key = key_path.read_text().strip()
        else:
            api_key = os.environ.get("WORKOS_API_KEY") or ""
            if not api_key:
                if not sys.stdin.isatty():
                    raise SetupError(
                        "Use --key-file or WORKOS_API_KEY without a terminal"
                    )
                api_key = getpass.getpass("Owner-provided WorkOS staging API key: ")
    web_origin = origin(args.web_origin)
    api_origin = origin(args.api_origin).replace("://localhost", "://127.0.0.1")
    root_updates = {
        "GE_ENVIRONMENT_NAME": "local",
        "GE_IDENTITY__BACKEND": "oidc",
        "GE_IDENTITY__WORKOS_CLIENT_ID": args.client_id,
        "GE_IDENTITY__OIDC_ISSUER": expected_issuer,
        # The API names this origin to an analysis job as its way back in.
        "GE_WEB_ORIGIN": web_origin,
    }
    web_updates = {
        "GE_ENVIRONMENT_NAME": "local",
        "GE_IDENTITY__BACKEND": "oidc",
        "WORKOS_CLIENT_ID": args.client_id,
        "WORKOS_API_KEY": api_key,
        "WORKOS_COOKIE_MAX_AGE": web.get(
            "WORKOS_COOKIE_MAX_AGE", str(LOCAL_COOKIE_MAX_AGE)
        ),
        "WORKOS_COOKIE_PASSWORD": web.get("WORKOS_COOKIE_PASSWORD")
        or secrets.token_urlsafe(48),
        "GE_WEB_ORIGIN": web_origin,
        "GE_API_INTERNAL_URL": api_origin,
        "NEXT_PUBLIC_WORKOS_REDIRECT_URI": web_origin + "/auth/callback",
    }
    validate_pair(
        root | root_updates, web | web_updates, owner_api_key=args.owner_api_key
    )
    write_pair(
        [
            (root_path, render(root_source, root_updates), root_source),
            (web_path, render(web_source, web_updates), web_source),
        ]
    )
    print("Updated .env and web/.env.local (0600); values are hidden.")
    print(
        "Confirm /auth/callback and /auth/signed-out are registered for the web origin."
    )
    print(
        "Restart the API and web; sign in and register model credentials in Settings."
    )


def main() -> int:
    """Expose setup/check options and redact unexpected I/O failures."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-id")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument(
        "--owner-api-key",
        action="store_true",
        help="Owner-only administrative server key mode; public PKCE is the default",
    )
    parser.add_argument("--web-origin", default="http://localhost:3000")
    parser.add_argument("--api-origin", default="http://127.0.0.1:8001")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        configure(args)
    except SetupError as exc:
        print(f"WorkOS setup refused: {exc}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError):
        print(
            "WorkOS setup failed; check local file access and encoding.",
            file=sys.stderr,
        )
        return 2
    except (EOFError, KeyboardInterrupt):
        print("WorkOS setup cancelled.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
