"""`ge_core.pinned_clis`: the one row list the image, beast and dev install from."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path

import pytest

from ge_core import pinned_clis
from ge_core.pinned_clis import (
    PINNED_CLIS,
    DigestMismatch,
    PinnedCli,
    VersionMismatch,
    check,
    child_env,
    install,
    load_rows,
    make_home,
    sweep_homes,
)

ROOT = Path(__file__).resolve().parents[3]
TARGET = "linux-x86_64"


def _tarball(member: str, payload: bytes) -> bytes:
    """A `.tar.gz` holding one executable `member`, shaped like the vendor archives."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _rows_file(tmp_path: Path, archives: dict[str, bytes], *, digest: str = "") -> Path:
    """A rows file pinning each named archive for TARGET by its real sha256."""
    lines = []
    for name, blob in archives.items():
        pinned = digest or f"sha256:{hashlib.sha256(blob).hexdigest()}"
        lines += [
            "[[cli]]",
            f'name = "{name}"',
            'version = "1.0.0"',
            f"[cli.artifacts.{TARGET}]",
            f'url = "https://example.invalid/{name}.tar.gz"',
            f'digest = "{pinned}"',
            f'member = "{name}-bin"',
        ]
    path = tmp_path / "rows.toml"
    path.write_text("\n".join(lines) + "\n")
    return path


def _fetcher(archives: dict[str, bytes], calls: list[str]):
    """A fetch that serves `archives` by URL basename and records each call."""

    def fetch(url: str, dest: Path) -> None:
        calls.append(url)
        dest.write_bytes(archives[url.rsplit("/", 1)[1].removesuffix(".tar.gz")])

    return fetch


def test_every_row_pins_linux_amd64_and_the_dev_laptop_by_https_and_digest() -> None:
    """The prod VM is x86_64; every row pins it, plus the laptop's darwin-arm64."""
    assert PINNED_CLIS
    for row in PINNED_CLIS:
        assert {"linux-x86_64", "darwin-arm64"} <= set(row.artifacts), row.name
        for artifact in row.artifacts.values():
            assert artifact.url.startswith("https://")
            assert artifact.digest.split(":")[0] in {"sha256", "sha512"}


def test_pinned_cli_rows_and_cli_catalog_adapters_name_the_same_clis() -> None:
    """Lane D's capability report derives CLI names from the adapters; a catalog
    CLI without a pinned row, or a row with no catalog, is refused by name."""
    from ge_core.adapters.model_catalogs import CLI_CATALOG_ADAPTERS

    adapters = set(CLI_CATALOG_ADAPTERS)
    rows = {row.name for row in PINNED_CLIS}
    assert adapters == rows, (
        f"adapters without a pinned row: {sorted(adapters - rows)}; "
        f"pinned rows without an adapter: {sorted(rows - adapters)}"
    )


def test_a_row_that_could_fetch_anything_is_refused(tmp_path: Path) -> None:
    """Plain-http urls, unknown digests and sign-in paths outside HOME never load."""
    good = 'member = "x"\n'
    for bad in (
        'url = "http://example.invalid/x"\ndigest = "sha256:' + "0" * 64 + '"\n' + good,
        'url = "https://example.invalid/x"\ndigest = "md5:' + "0" * 32 + '"\n' + good,
    ):
        path = tmp_path / "rows.toml"
        path.write_text(
            f'[[cli]]\nname = "x"\nversion = "1"\n[cli.artifacts.{TARGET}]\n{bad}'
        )
        with pytest.raises(ValueError):
            load_rows(path)
    path.write_text(
        '[[cli]]\nname = "x"\nversion = "1"\nsignin_file = "../escape"\n'
        f'[cli.artifacts.{TARGET}]\nurl = "https://example.invalid/x"\n'
        f'digest = "sha256:{"0" * 64}"\n{good}'
    )
    with pytest.raises(ValueError, match="inside HOME"):
        load_rows(path)
    path.write_text(
        '[[cli]]\nname = "x"\nversion = "1"\nkeyring = "true"\n'
        f'[cli.artifacts.{TARGET}]\nurl = "https://example.invalid/x"\n'
        f'digest = "sha256:{"0" * 64}"\n{good}'
    )
    with pytest.raises(ValueError, match="keyring must be true or false"):
        load_rows(path)


def test_install_refuses_an_artifact_whose_digest_does_not_match(
    tmp_path: Path,
) -> None:
    """A tampered download never reaches `dest`, and no partial file is left."""
    archives = {"fakecli": _tarball("fakecli-bin", b"#!/bin/sh\n")}
    rows = load_rows(_rows_file(tmp_path, archives, digest="sha256:" + "0" * 64))
    dest, cache = tmp_path / "bin", tmp_path / "cache"

    with pytest.raises(DigestMismatch):
        install(rows, dest, cache=cache, target=TARGET, fetch=_fetcher(archives, []))

    assert not (dest / "fakecli").exists()
    assert list(cache.iterdir()) == []


def test_install_puts_the_named_member_on_dest_as_an_executable(tmp_path: Path) -> None:
    """The archive member lands as `dest/<name>` at 0755, and a repeat is a no-op."""
    payload = b"#!/bin/sh\necho fakecli 1.0.0\n"
    archives = {"fakecli": _tarball("fakecli-bin", payload)}
    rows = load_rows(_rows_file(tmp_path, archives))
    calls: list[str] = []
    dest, cache = tmp_path / "bin", tmp_path / "cache"

    install(rows, dest, cache=cache, target=TARGET, fetch=_fetcher(archives, calls))
    install(rows, dest, cache=cache, target=TARGET, fetch=_fetcher(archives, calls))

    binary = dest / "fakecli"
    assert binary.read_bytes() == payload
    assert stat.S_IMODE(binary.stat().st_mode) == 0o755
    assert len(calls) == 1


def test_a_tampered_cached_archive_is_fetched_again(tmp_path: Path) -> None:
    """The cache is re-verified on every use, never trusted by name."""
    archives = {"fakecli": _tarball("fakecli-bin", b"#!/bin/sh\n")}
    rows = load_rows(_rows_file(tmp_path, archives))
    calls: list[str] = []
    cache = tmp_path / "cache"
    install(
        rows,
        tmp_path / "a",
        cache=cache,
        target=TARGET,
        fetch=_fetcher(archives, calls),
    )
    (cached,) = cache.iterdir()
    cached.write_bytes(b"tampered")

    install(
        rows,
        tmp_path / "b",
        cache=cache,
        target=TARGET,
        fetch=_fetcher(archives, calls),
    )

    assert len(calls) == 2
    assert (tmp_path / "b" / "fakecli").read_bytes() == b"#!/bin/sh\n"


def test_a_new_row_installs_with_no_other_edit(tmp_path: Path) -> None:
    """Adding a CLI is a row: three rows install three binaries through one call."""
    archives = {
        name: _tarball(f"{name}-bin", f"#!/bin/sh\necho {name} 1.0.0\n".encode())
        for name in ("alpha", "beta", "gamma")
    }
    rows = load_rows(_rows_file(tmp_path, archives))

    installed = install(
        rows,
        tmp_path / "bin",
        cache=tmp_path / "cache",
        target=TARGET,
        fetch=_fetcher(archives, []),
    )

    assert sorted(path.name for path in installed) == ["alpha", "beta", "gamma"]
    check(rows, tmp_path / "bin", home_base=tmp_path / "homes")


def test_check_refuses_a_binary_that_reports_another_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`check` runs the binary in its own home with only the allowlisted env."""
    seen = tmp_path / "seen-env"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "fakecli"
    script.write_text(f'#!/bin/sh\nenv > "{seen}"\necho "fakecli $FAKE_VERSION"\n')
    script.chmod(0o755)
    monkeypatch.setenv("GE_FAKE_SECRET", "never-forwarded")
    row = PinnedCli(
        name="fakecli", version="1.0.0", artifacts={}, env={"FAKE_VERSION": "0.0.1"}
    )

    with pytest.raises(VersionMismatch):
        check([row], bindir, home_base=tmp_path / "homes")

    forwarded = dict(line.split("=", 1) for line in seen.read_text().splitlines())
    assert "GE_FAKE_SECRET" not in forwarded
    assert Path(forwarded["HOME"]).parent == tmp_path / "homes"
    assert list((tmp_path / "homes").iterdir()) == []
    check(
        [
            PinnedCli(
                name="fakecli",
                version="1.0.0",
                artifacts={},
                env={"FAKE_VERSION": "1.0.0"},
            )
        ],
        bindir,
        home_base=tmp_path / "homes",
    )


def test_check_accepts_relative_paths_as_release_sh_and_mise_pass_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding: `--bindir .ge-data/...` must not resolve against the home."""
    monkeypatch.chdir(tmp_path)
    bindir = Path(".ge-data/tools/clis/bin")
    bindir.mkdir(parents=True)
    script = bindir / "fakecli"
    script.write_text('#!/bin/sh\n[ "${HOME#/}" != "$HOME" ] && echo "fakecli 1.0.0"\n')
    script.chmod(0o755)
    row = PinnedCli(name="fakecli", version="1.0.0", artifacts={})

    check([row], bindir, home_base=Path(".ge-data/secrets/cli-homes"))


def test_a_home_is_private_under_the_declared_root_and_holds_only_the_signin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0700 home, 0600 sign-in file, and an env that names only that home."""
    agy = pinned_clis.pinned_cli("agy")
    assert agy is not None and agy.signin_file is not None
    monkeypatch.setenv("GE_FAKE_SECRET", "never-forwarded")
    root = tmp_path / "cli-homes"

    home = make_home(root, agy, '{"token": {}}')

    assert home.parent == root
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    signin = home / agy.signin_file
    assert signin.read_text() == '{"token": {}}'
    assert stat.S_IMODE(signin.stat().st_mode) == 0o600
    files = sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_file())
    # macOS adds only the home's own throwaway keychain and its search-list prefs.
    assert [f for f in files if not f.startswith("Library/")] == [agy.signin_file]
    env = child_env(agy, home)
    assert env["HOME"] == str(home) and env["TMPDIR"] == str(home / "tmp")
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "1"
    assert "GE_FAKE_SECRET" not in env


def test_the_sweep_removes_only_stale_cli_homes(tmp_path: Path) -> None:
    """A dead process's home goes; a live call's home and other files stay."""
    root = tmp_path / "cli-homes"
    stale, live, other = root / "ge-cli-dead", root / "ge-cli-live", root / "keep"
    for directory in (stale, live, other):
        directory.mkdir(parents=True)
    (stale / "token").write_text("x")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    os.utime(other, (old, old))

    sweep_homes(root)

    assert not stale.exists()
    assert live.exists() and other.exists()


def test_mise_dev_installs_the_pinned_clis_and_puts_them_first_on_path() -> None:
    """Dev runs the same pinned binaries: `mise run dev` installs them first."""
    tasks = tomllib.loads((ROOT / "mise.toml").read_text())["tasks"]

    clis = tasks["clis"]["run"]
    assert "ge_core.pinned_clis" in clis and "install" in clis and "check" in clis
    assert "--dest .ge-data/tools/clis/bin" in clis
    assert "--home-base .ge-data/secrets/cli-homes" in clis
    assert tasks["dev"]["depends"] == ["clis"]
    assert 'PATH="$PWD/.ge-data/tools/clis/bin:$PATH"' in tasks["dev"]["run"]


def test_a_macos_home_gets_its_own_empty_keychain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-10-01: agy saves its token through the OS keyring; in a private HOME
    macOS found no keychain and asked the operator to "Reset To Defaults"."""
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(argv: list[str], **kwargs: object) -> None:
        """Record each `security` call instead of running it."""
        calls.append((argv, kwargs["env"]))  # type: ignore[arg-type]

    monkeypatch.setattr(pinned_clis.sys, "platform", "darwin")
    monkeypatch.setattr(pinned_clis.subprocess, "run", run)
    agy = pinned_clis.pinned_cli("agy")
    assert agy is not None

    home = make_home(tmp_path / "cli-homes", agy, '{"token": {}}')

    keychain = str(home / pinned_clis.HOME_KEYCHAIN)
    verbs = [argv[1] for argv, _ in calls]
    assert verbs == [
        "create-keychain",
        "set-keychain-settings",
        "default-keychain",
        "list-keychains",
        "unlock-keychain",
    ]
    assert all(
        argv[0] == "/usr/bin/security" and argv[-1] == keychain for argv, _ in calls
    )
    assert all(env["HOME"] == str(home) for _, env in calls)


def test_a_linux_home_has_no_keychain_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux has no keychain service; the home is the sign-in file alone."""
    monkeypatch.setattr(pinned_clis.sys, "platform", "linux")
    monkeypatch.setattr(pinned_clis.subprocess, "run", pytest.fail)
    agy = pinned_clis.pinned_cli("agy")
    assert agy is not None
    home = make_home(tmp_path / "cli-homes", agy, '{"token": {}}')
    assert not (home / "Library").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="needs the macOS security tool")
def test_the_real_keychain_lands_in_the_home_and_leaves_the_users_alone(
    tmp_path: Path,
) -> None:
    """Against /usr/bin/security: the home's default keychain is its own, and an
    item stored under that HOME never reaches the operator's keychain."""
    agy = pinned_clis.pinned_cli("agy")
    assert agy is not None
    before = subprocess.run(
        ["/usr/bin/security", "default-keychain"], capture_output=True, text=True
    ).stdout
    home = make_home(tmp_path / "cli-homes", agy, '{"token": {}}')
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    default = subprocess.run(
        ["/usr/bin/security", "default-keychain", "-d", "user"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    ).stdout
    assert str(home) in default
    subprocess.run(
        [
            "/usr/bin/security",
            "add-generic-password",
            "-U",
            "-s",
            "ge-test",
            "-a",
            "a",
            "-w",
            "w",
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    mine = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", "ge-test", "-a", "a"],
        capture_output=True,
    )
    assert mine.returncode != 0
    after = subprocess.run(
        ["/usr/bin/security", "default-keychain"], capture_output=True, text=True
    ).stdout
    assert after == before


def test_a_cli_without_a_keyring_gets_no_keychain_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a row that declares `keyring` pays for the keychain; codex does not."""
    monkeypatch.setattr(pinned_clis.sys, "platform", "darwin")
    monkeypatch.setattr(pinned_clis.subprocess, "run", pytest.fail)
    codex = pinned_clis.pinned_cli("codex")
    assert codex is not None and not codex.keyring
    home = make_home(tmp_path / "cli-homes", codex)
    assert not (home / "Library").exists()


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(1, ["/usr/bin/security"]),
        subprocess.TimeoutExpired(["/usr/bin/security"], 30),
    ],
)
def test_a_failing_keychain_step_is_an_oserror_and_leaves_no_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Catalog callers map OSError to unavailable; the half-built home is removed."""

    def run(*_args: object, **_kwargs: object) -> None:
        """Fail the way `security` would."""
        raise error

    monkeypatch.setattr(pinned_clis.sys, "platform", "darwin")
    monkeypatch.setattr(pinned_clis.subprocess, "run", run)
    agy = pinned_clis.pinned_cli("agy")
    assert agy is not None
    root = tmp_path / "cli-homes"
    with pytest.raises(OSError):
        make_home(root, agy, '{"token": {}}')
    assert list(root.iterdir()) == []
