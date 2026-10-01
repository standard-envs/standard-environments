"""The vendor CLIs pinned in `pinned_clis.toml`, and how each runs; stdlib only, since
the image runs this as a script (`install`, `check`) before ge-core is installed."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType

ROWS_PATH = Path(__file__).with_name("pinned_clis.toml")
#: Every per-call home is `<root>/ge-cli-*`; the sweep removes only these.
HOME_PREFIX = "ge-cli-"
#: A leftover home older than this belongs to a dead process, not a live call.
STALE_HOME_SECONDS = 600
#: The only parent variables a vendor CLI sees; secrets in the API env stay there.
INHERITED_ENV = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
)
_DIGEST_LENGTHS = {"sha256": 64, "sha512": 128}

Fetch = Callable[[str, Path], None]


class DigestMismatch(RuntimeError):
    """A downloaded artifact is not the one its row pins."""


class VersionMismatch(RuntimeError):
    """An installed binary does not report the version its row pins."""


@dataclass(frozen=True, slots=True)
class Artifact:
    """One platform's release archive: its url, its digest, and the binary inside."""

    url: str
    digest: str
    member: str


@dataclass(frozen=True, slots=True)
class PinnedCli:
    """One vendor CLI row: command name, pinned version and per-platform artifacts."""

    name: str
    version: str
    artifacts: Mapping[str, Artifact]
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    #: Where the CLI reads its sign-in under HOME, for CLIs that need one.
    signin_file: str | None = None
    #: Text on stderr meaning the CLI refused the seeded sign-in.
    signin_refusal: str | None = None
    #: The CLI saves its sign-in through the OS keyring, so a macOS home gets its own.
    keyring: bool = False


def _artifact(cli: str, target: str, raw: Mapping[str, object]) -> Artifact:
    """Validate one artifact table; a row that could fetch anything is refused."""
    url, digest, member = (str(raw.get(key, "")) for key in ("url", "digest", "member"))
    algo, _, hexdigest = digest.partition(":")
    if not url.startswith("https://"):
        raise ValueError(f"{cli} {target}: artifact url must be https")
    if len(hexdigest) != _DIGEST_LENGTHS.get(algo, -1) or not all(
        c in "0123456789abcdef" for c in hexdigest
    ):
        raise ValueError(f"{cli} {target}: digest must be sha256:<hex> or sha512:<hex>")
    if not member or "/" in member:
        raise ValueError(f"{cli} {target}: member must name one file in the archive")
    return Artifact(url=url, digest=digest, member=member)


def _row(raw: Mapping[str, object]) -> PinnedCli:
    """Validate one `[[cli]]` table into a row."""
    name, version = str(raw.get("name", "")), str(raw.get("version", ""))
    if not name or not version:
        raise ValueError("every pinned CLI row needs a name and a version")
    artifacts = raw.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError(f"{name}: no artifacts")
    signin = raw.get("signin_file")
    if signin is not None:
        path = PurePosixPath(str(signin))
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"{name}: signin_file must stay inside HOME")
    env = raw.get("env") or {}
    if not isinstance(env, dict):
        raise ValueError(f"{name}: env must be a table")
    refusal = raw.get("signin_refusal")
    keyring = raw.get("keyring", False)
    if not isinstance(keyring, bool):
        raise ValueError(f"{name}: keyring must be true or false")
    return PinnedCli(
        name=name,
        version=version,
        artifacts=MappingProxyType(
            {
                target: _artifact(name, target, spec)
                for target, spec in artifacts.items()
            }
        ),
        env=MappingProxyType({str(k): str(v) for k, v in env.items()}),
        signin_file=None if signin is None else str(signin),
        signin_refusal=None if refusal is None else str(refusal),
        keyring=keyring,
    )


def load_rows(path: Path = ROWS_PATH) -> tuple[PinnedCli, ...]:
    """Every row in `path`, validated; a repeated name is refused."""
    rows = tuple(_row(raw) for raw in tomllib.loads(path.read_text())["cli"])
    names = [row.name for row in rows]
    if len(set(names)) != len(names):
        raise ValueError("a pinned CLI name appears twice")
    return rows


PINNED_CLIS: tuple[PinnedCli, ...] = load_rows()


def pinned_cli(name: str) -> PinnedCli | None:
    """The row for command `name`, or None when it is not pinned."""
    return next((row for row in PINNED_CLIS if row.name == name), None)


def current_platform() -> str:
    """This host's artifact key: `linux-x86_64`, `darwin-arm64`, and so on."""
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    return f"{sys.platform}-{machine}"


def _hexdigest(path: Path, algo: str) -> str:
    """`path`'s digest under `algo`, read in chunks."""
    digest = hashlib.new(algo)
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _matches(path: Path, digest: str) -> bool:
    """Whether `path` exists and hashes to `digest` (`<algo>:<hex>`)."""
    algo, _, expected = digest.partition(":")
    return path.is_file() and _hexdigest(path, algo) == expected


def _https_fetch(url: str, dest: Path) -> None:
    """Download `url` to `dest`; only https is ever fetched."""
    if not url.startswith("https://"):
        raise ValueError("pinned CLI artifacts are fetched over https only")
    with urllib.request.urlopen(url, timeout=120) as response, dest.open("wb") as out:
        shutil.copyfileobj(response, out, 1024 * 1024)


def _archive(artifact: Artifact, cache: Path, fetch: Fetch) -> Path:
    """The verified archive for `artifact` in `cache`, fetched when absent or bad."""
    cache.mkdir(parents=True, exist_ok=True)
    cached = cache / artifact.digest.replace(":", "-")
    if _matches(cached, artifact.digest):
        return cached
    partial = cached.with_name(cached.name + ".part")
    partial.unlink(missing_ok=True)
    fetch(artifact.url, partial)
    if not _matches(partial, artifact.digest):
        partial.unlink(missing_ok=True)
        raise DigestMismatch(f"{artifact.url} does not match {artifact.digest}")
    partial.replace(cached)
    return cached


def install(
    rows: Sequence[PinnedCli],
    dest: Path,
    *,
    cache: Path,
    target: str | None = None,
    fetch: Fetch = _https_fetch,
) -> list[Path]:
    """Put every row's binary for `target` at `dest/<name>`, each from a verified
    archive; an install whose marker and binary still match is left alone."""
    target = target or current_platform()
    dest.mkdir(parents=True, exist_ok=True)
    installed: list[Path] = []
    for row in rows:
        artifact = row.artifacts.get(target)
        if artifact is None:
            raise KeyError(f"{row.name} pins no artifact for {target}")
        binary, marker = dest / row.name, dest / f".{row.name}.digest"
        recorded = marker.read_text().split() if marker.is_file() else []
        current = recorded[:1] == [artifact.digest] and len(recorded) == 2
        if current and _matches(binary, f"sha256:{recorded[1]}"):
            installed.append(binary)
            continue
        archive = _archive(artifact, cache, fetch)
        partial = dest / f".{row.name}.part"
        with tarfile.open(archive, "r:gz") as tar:
            member = tar.getmember(artifact.member)
            source = tar.extractfile(member) if member.isfile() else None
            if source is None:
                raise DigestMismatch(f"{artifact.member} is not a file in the archive")
            with source, partial.open("wb") as out:
                shutil.copyfileobj(source, out, 1024 * 1024)
        partial.chmod(0o755)
        partial.replace(binary)
        marker.write_text(f"{artifact.digest} {_hexdigest(binary, 'sha256')}\n")
        installed.append(binary)
    return installed


def _mkdir_private(path: Path) -> None:
    """Create `path` and any missing parents at 0700 (mkdir's mode meets the umask)."""
    missing = [p for p in (path, *path.parents) if not p.exists()]
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)


#: The home's own empty keychain on macOS (`private_keychain`).
HOME_KEYCHAIN = "Library/Keychains/ge-cli.keychain-db"
_SECURITY = "/usr/bin/security"


def private_keychain(home: Path) -> None:
    """macOS: an empty keychain as this home's default and only one, so a CLI's keyring
    write (agy's token) lands here, never in the operator's keychain or a dialog."""
    keychain = home / HOME_KEYCHAIN
    _mkdir_private(keychain.parent)
    # `security` saves the default and search list here only if the folder exists.
    _mkdir_private(home / "Library" / "Preferences")
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    for args in (
        ("create-keychain", "-p", ""),
        ("set-keychain-settings",),  # no auto-lock while a call runs
        ("default-keychain", "-d", "user", "-s"),
        ("list-keychains", "-d", "user", "-s"),
        ("unlock-keychain", "-p", ""),
    ):
        try:
            subprocess.run(
                [_SECURITY, *args, str(keychain)],
                env=env,
                check=True,
                capture_output=True,
                timeout=30,
            )
        except subprocess.SubprocessError as exc:  # callers map OSError to unavailable
            raise OSError(f"security {args[0]} failed for the CLI home") from exc


def make_home(root: Path, cli: PinnedCli, secret: str | None = None) -> Path:
    """A fresh 0700 home under the declared `root`, holding only `cli`'s sign-in
    file when `secret` is given; the caller removes it."""
    root = root.resolve()  # HOME and TMPDIR must not depend on the child's cwd
    _mkdir_private(root)
    home = Path(tempfile.mkdtemp(prefix=HOME_PREFIX, dir=root))
    try:
        (home / "tmp").mkdir(mode=0o700)
        if cli.keyring and sys.platform == "darwin":
            private_keychain(home)
        if secret is not None:
            if cli.signin_file is None:
                raise ValueError(f"{cli.name} takes no sign-in file")
            path = home / cli.signin_file
            _mkdir_private(path.parent)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as out:
                out.write(secret)
    except BaseException:
        shutil.rmtree(home, ignore_errors=True)
        raise
    return home


def child_env(cli: PinnedCli, home: Path) -> dict[str, str]:
    """The whole environment `cli` runs with: the allowlisted parent variables,
    `HOME` and `TMPDIR` inside its own home, then the row's own settings."""
    env = {name: os.environ[name] for name in INHERITED_ENV if name in os.environ}
    env.update(HOME=str(home), TMPDIR=str(home / "tmp"))
    env.update(cli.env)
    return env


def sweep_homes(root: Path, *, older_than: float = STALE_HOME_SECONDS) -> None:
    """Remove `ge-cli-*` homes a dead process left under `root`; live calls stay."""
    if not root.is_dir():
        return
    cutoff = time.time() - older_than
    for child in root.iterdir():
        if (
            child.name.startswith(HOME_PREFIX)
            and child.is_dir()
            and not child.is_symlink()
            and child.stat().st_mtime < cutoff
        ):
            shutil.rmtree(child, ignore_errors=True)


def check(rows: Sequence[PinnedCli], bindir: Path, *, home_base: Path) -> None:
    """Run each `<bindir>/<name> --version` in its own home under `home_base` and
    refuse any binary that does not report its row's version."""
    bindir = bindir.resolve()  # the binary runs with its fresh home as the cwd
    for row in rows:
        home = make_home(home_base, row)
        try:
            done = subprocess.run(
                [str(bindir / row.name), "--version"],
                env=child_env(row, home),
                cwd=home,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        finally:
            shutil.rmtree(home, ignore_errors=True)
        if done.returncode != 0 or row.version not in done.stdout.split():
            raise VersionMismatch(
                f"{row.name} --version did not report {row.version}: "
                f"{done.stdout.strip()[:200]!r}"
            )


def verify(
    rows: Sequence[PinnedCli], *, cache: Path, fetch: Fetch = _https_fetch
) -> None:
    """Fetch every platform's artifact for every row and check each digest."""
    for row in rows:
        for artifact in row.artifacts.values():
            _archive(artifact, cache, fetch)


def main(argv: list[str] | None = None) -> int:
    """`install`, `check` or `verify` the pinned CLIs from the command line."""
    parser = argparse.ArgumentParser(prog="pinned_clis", description=__doc__)
    parser.add_argument("--rows", type=Path, default=ROWS_PATH)
    commands = parser.add_subparsers(dest="command", required=True)
    install_cmd = commands.add_parser("install")
    install_cmd.add_argument("--dest", type=Path, required=True)
    install_cmd.add_argument("--cache", type=Path, required=True)
    check_cmd = commands.add_parser("check")
    check_cmd.add_argument("--bindir", type=Path, required=True)
    check_cmd.add_argument("--home-base", type=Path, required=True)
    verify_cmd = commands.add_parser("verify")
    verify_cmd.add_argument("--cache", type=Path, required=True)
    args = parser.parse_args(argv)
    rows = load_rows(args.rows)
    if args.command == "install":
        for binary in install(rows, args.dest, cache=args.cache):
            print(f"installed {binary}")
    elif args.command == "check":
        check(rows, args.bindir, home_base=args.home_base)
        print(", ".join(f"{row.name} {row.version}" for row in rows), "ok")
    else:
        verify(rows, cache=args.cache)
        print("every pinned artifact matches its digest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
