"""`ge_core.pinned_clis`: the linux rows beast installs, and the home helpers."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from ge_core import pinned_clis
from ge_core.cli_listing import LISTING_ROWS, ListingKind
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
    pinned_cli,
    plugin_harnesses,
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


def test_every_row_pins_linux_builds_only_by_https_and_digest() -> None:
    """Beast's classifier runs the linux x86_64 build and arm64 grading containers the
    linux arm64 one; no laptop runs a vendor CLI, so no darwin build is pinned (U9)."""
    assert PINNED_CLIS
    for row in PINNED_CLIS:
        if row.run is not None and row.run.command:
            assert not row.artifacts, row.name  # the image holds its runner
            continue
        if row.name in ("opencode", "pi"):  # an external runner installs these from npm
            assert row.run is not None and row.run.external_only
            assert not row.artifacts, row.name
            continue
        assert "linux-x86_64" in row.artifacts, row.name
        assert set(row.artifacts) <= {"linux-x86_64", "linux-arm64"}, row.name
        for artifact in row.artifacts.values():
            assert artifact.url.startswith("https://")
            assert artifact.digest.split(":")[0] in {"sha256", "sha512"}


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


def test_a_tree_installs_the_package_and_links_the_command(tmp_path: Path) -> None:
    """A directory package links its command at the package, not a lone file."""
    script = b"#!/bin/sh\necho 2026.11.13-eacade1\n"
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w:gz") as tar:
        for name, data in (
            ("dist-package/cursor-agent", script),
            ("dist-package/node_modules/node-gyp-build/bin.js", b"nested"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("dist-package/node")
        link.type = tarfile.SYMTYPE
        link.linkname = "cursor-agent"
        tar.addfile(link)
    archive = blob.getvalue()
    digest = hashlib.sha256(archive).hexdigest()
    rows = tmp_path / "rows.toml"
    rows.write_text(
        '[[cli]]\nname = "cursor"\nversion = "2026.11.13-eacade1"\n'
        'harbor_agent = "cursor-cli"\n'
        f"[cli.artifacts.{TARGET}]\n"
        'url = "https://example.invalid/agent.tar.gz"\n'
        f'digest = "sha256:{digest}"\nmember = "cursor-agent"\ntree = "dist-package"\n'
    )
    dest, cache = tmp_path / "bin", tmp_path / "cache"

    install(
        load_rows(rows),
        dest,
        cache=cache,
        target=TARGET,
        fetch=lambda _url, path: path.write_bytes(archive),
    )

    link = dest / "cursor"
    assert link.is_symlink()
    assert os.readlink(link) == ".cursor.pkg/cursor-agent"
    nested = dest / ".cursor.pkg" / "node_modules" / "node-gyp-build" / "bin.js"
    assert nested.read_bytes() == b"nested"
    assert (dest / ".cursor.pkg" / "node").is_symlink()
    assert pinned_clis.pinned_cli("cursor-cli") is pinned_clis.pinned_cli("cursor")


def test_a_tree_refuses_a_member_or_link_that_leaves_the_package(
    tmp_path: Path,
) -> None:
    """An archive member or symlink outside the package is not extracted."""
    script = b"#!/bin/sh\necho ok\n"
    outside = tmp_path / "outside"
    for name, linkname in (
        ("dist-package/../outside", None),
        ("dist-package/escape", "../outside"),
    ):
        blob = io.BytesIO()
        with tarfile.open(fileobj=blob, mode="w:gz") as tar:
            info = tarfile.TarInfo("dist-package/cursor-agent")
            info.size = len(script)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(script))
            escaped = tarfile.TarInfo(name)
            if linkname is None:
                escaped.size = 4
                tar.addfile(escaped, io.BytesIO(b"pwn\n"))
            else:
                escaped.type = tarfile.SYMTYPE
                escaped.linkname = linkname
                tar.addfile(escaped)
        archive = blob.getvalue()
        digest = hashlib.sha256(archive).hexdigest()
        rows = tmp_path / "rows.toml"
        rows.write_text(
            '[[cli]]\nname = "cursor"\nversion = "2026.11.13-eacade1"\n'
            f"[cli.artifacts.{TARGET}]\n"
            'url = "https://example.invalid/agent.tar.gz"\n'
            f'digest = "sha256:{digest}"\nmember = "cursor-agent"\n'
            'tree = "dist-package"\n'
        )

        with pytest.raises(DigestMismatch):
            install(
                load_rows(rows),
                tmp_path / "bin",
                cache=tmp_path / "cache",
                target=TARGET,
                fetch=lambda _url, path, payload=archive: path.write_bytes(payload),
            )

    assert not outside.exists()


def test_a_gateway_files_path_must_stay_inside_home(tmp_path: Path) -> None:
    """A row's gateway file is written under HOME, so a path out of it never loads."""
    path = tmp_path / "rows.toml"
    for escape in ("../escape", "/etc/passwd"):
        path.write_text(_AGY_ROW + f'[cli.run.gateway_files]\n"{escape}" = "x"\n')
        with pytest.raises(ValueError, match="gateway_files must stay inside HOME"):
            load_rows(path)

    path.write_text(_AGY_ROW + '[cli.run.gateway_files]\n".ok/c.toml" = "x"\n')
    (row,) = load_rows(path)
    assert dict(row.run.gateway_files) == {".ok/c.toml": "x"}


_AGY_ROW = (
    '[[cli]]\nname = "agy"\nversion = "1"\n'
    'env = { AGY_CLI_DISABLE_AUTO_UPDATE = "1", KEPT = "yes" }\n'
    f'[cli.artifacts.{TARGET}]\nurl = "https://example.invalid/x"\n'
    f'digest = "sha256:{"0" * 64}"\nmember = "x"\n'
    '[cli.run]\nskills_dir = ".skills"\nargv = ["{prompt}"]\n'
    'harbor_agent = "antigravity-cli"\n'
)


def test_a_clis_update_switch_wins_over_its_rows_own_env(tmp_path: Path) -> None:
    """agy ignores `1` and swaps in its latest build (probed 2026-10-25), so the
    update table's value reaches the CLI whatever its row says."""
    path = tmp_path / "rows.toml"
    path.write_text(
        '[update_off]\nantigravity-cli = { AGY_CLI_DISABLE_AUTO_UPDATE = "true" }\n\n'
        + _AGY_ROW
    )

    (row,) = load_rows(path)

    assert dict(row.env) == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true", "KEPT": "yes"}


def test_an_update_switch_names_only_env_variables(tmp_path: Path) -> None:
    """A switch goes into a process environment, so a key that is not a variable
    name is refused."""
    path = tmp_path / "rows.toml"
    path.write_text(
        '[update_off]\nantigravity-cli = { "x; id" = "true" }\n\n' + _AGY_ROW
    )

    with pytest.raises(ValueError, match="update_off"):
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


def test_a_nested_member_installs_as_the_rows_name(tmp_path: Path) -> None:
    """npm's linux tarball nests the binary (`package/vendor/.../bin/codex`, the
    harness release row's member); it still lands as `dest/<name>`."""
    member = "package/vendor/x86_64-unknown-linux-musl/bin/codex"
    blob = _tarball(member, b"#!/bin/sh\necho codex-cli 1.0.0\n")
    path = tmp_path / "rows.toml"
    path.write_text(
        f'[[cli]]\nname = "codex"\nversion = "1.0.0"\n[cli.artifacts.{TARGET}]\n'
        'url = "https://example.invalid/codex.tar.gz"\n'
        f'digest = "sha256:{hashlib.sha256(blob).hexdigest()}"\nmember = "{member}"\n'
    )

    install(
        load_rows(path),
        tmp_path / "bin",
        cache=tmp_path / "cache",
        target=TARGET,
        fetch=_fetcher({"codex": blob}, []),
    )

    assert (tmp_path / "bin" / "codex").read_bytes().startswith(b"#!/bin/sh")


def test_a_bare_binary_artifact_installs_without_extraction(tmp_path: Path) -> None:
    """grok's linux build is the executable itself: a row with no member installs the
    verified download as `dest/<name>`, and a repeat is a no-op."""
    payload = b"\x7fELF grok 1.0.0"
    path = tmp_path / "rows.toml"
    path.write_text(
        f'[[cli]]\nname = "grok"\nversion = "1.0.0"\n[cli.artifacts.{TARGET}]\n'
        'url = "https://example.invalid/grok-1.0.0-linux-x86_64"\n'
        f'digest = "sha256:{hashlib.sha256(payload).hexdigest()}"\n'
    )
    rows, calls = load_rows(path), []
    dest, cache = tmp_path / "bin", tmp_path / "cache"
    fetch = _fetcher({"grok-1.0.0-linux-x86_64": payload}, calls)

    install(rows, dest, cache=cache, target=TARGET, fetch=fetch)
    install(rows, dest, cache=cache, target=TARGET, fetch=fetch)

    binary = dest / "grok"
    assert binary.read_bytes() == payload
    assert stat.S_IMODE(binary.stat().st_mode) == 0o755
    assert len(calls) == 1
    path.write_text(path.read_text() + 'helpers = ["grok-helper"]\n')
    with pytest.raises(ValueError, match="helpers"):
        load_rows(path)


@pytest.mark.parametrize("member", ["", "/usr/bin/codex", "../codex", "a/../../codex"])
def test_a_member_outside_the_archive_is_refused(tmp_path: Path, member: str) -> None:
    """An empty, absolute or `..` member never loads as a row."""
    path = tmp_path / "rows.toml"
    path.write_text(
        f'[[cli]]\nname = "x"\nversion = "1"\n[cli.artifacts.{TARGET}]\n'
        f'url = "https://example.invalid/x"\ndigest = "sha256:{"0" * 64}"\n'
        f'member = "{member}"\n'
    )

    with pytest.raises(ValueError, match="member"):
        load_rows(path)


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


def test_a_download_names_a_generic_client_not_pythons_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """downloads.cursor.com answers 403 to Python's default client name, so every
    artifact download sends one of its own."""
    sent: list[object] = []

    # Code rule 2: every function gets a docstring, stubs included.
    def urlopen(request: object, timeout: float) -> io.BytesIO:
        """Record the request and serve a canned artifact."""
        sent.append(request)
        return io.BytesIO(b"artifact")

    monkeypatch.setattr(pinned_clis.urllib.request, "urlopen", urlopen)
    dest = tmp_path / "artifact"

    pinned_clis._https_fetch("https://downloads.cursor.com/a.tar.gz", dest)

    # urllib copies a request's own headers to the next hop when it follows a redirect,
    # so a redirected download keeps this name; this stub follows no redirect.
    (request,) = sent
    assert isinstance(request, pinned_clis.urllib.request.Request), "bare URL"
    assert request.full_url == "https://downloads.cursor.com/a.tar.gz"
    agent = request.get_header("User-agent")
    assert agent and not agent.startswith("Python-urllib")
    assert dest.read_bytes() == b"artifact"


def test_the_verifier_installer_repeats_the_client_name() -> None:
    """The image installer cannot import ge_core, so its copy of the client name must
    equal this one; naming its path here makes an edit to either select this test."""
    path = ROOT / "images" / "verifier" / "install_judge_clis.py"
    spec = importlib.util.spec_from_file_location("ge_install_judge_clis", path)
    assert spec is not None and spec.loader is not None
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)

    assert installer.USER_AGENT == pinned_clis.USER_AGENT


def test_a_rows_helpers_install_beside_its_binary(tmp_path: Path) -> None:
    """codex 0.162 runs its shell tool through `codex-code-mode-host`, which it finds
    next to itself; a row's helpers come from the same archive and land beside it."""
    vendor = "package/vendor/x86_64-unknown-linux-musl/bin"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, body in (
            ("codex", b"#!/bin/sh\n"),
            ("codex-code-mode-host", b"host"),
        ):
            info = tarfile.TarInfo(f"{vendor}/{name}")
            info.size, info.mode = len(body), 0o755
            tar.addfile(info, io.BytesIO(body))
    blob = buffer.getvalue()
    path = tmp_path / "rows.toml"
    path.write_text(
        f'[[cli]]\nname = "codex"\nversion = "1.0.0"\n[cli.artifacts.{TARGET}]\n'
        'url = "https://example.invalid/codex.tar.gz"\n'
        f'digest = "sha256:{hashlib.sha256(blob).hexdigest()}"\n'
        f'member = "{vendor}/codex"\nhelpers = ["{vendor}/codex-code-mode-host"]\n'
    )
    dest = tmp_path / "bin"

    install(
        load_rows(path),
        dest,
        cache=tmp_path / "cache",
        target=TARGET,
        fetch=_fetcher({"codex": blob}, []),
    )

    helper = dest / "codex-code-mode-host"
    assert helper.read_bytes() == b"host"
    assert stat.S_IMODE(helper.stat().st_mode) == 0o755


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


def test_check_accepts_relative_paths_as_release_sh_passes_them(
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
    assert files == [agy.signin_file]
    env = child_env(agy, home)
    assert env["HOME"] == str(home) and env["TMPDIR"] == str(home / "tmp")
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert "GE_FAKE_SECRET" not in env


def test_headless_claude_waits_for_its_background_agents(tmp_path: Path) -> None:
    """Analysis 4869818b: Opus ended its turn on two background helpers, and Claude's
    10-minute wait stopped them before the report was written."""
    claude = pinned_clis.pinned_cli("claude-code")
    assert claude is not None

    env = child_env(claude, tmp_path)

    assert env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == "0"


def test_child_env_forwards_corepack_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`child_env` preserves `COREPACK_HOME` so sandboxed CLIs keep the shared cache."""
    claude = pinned_clis.pinned_cli("claude-code")
    assert claude is not None
    monkeypatch.setenv("COREPACK_HOME", "/opt/corepack")

    env = child_env(claude, tmp_path)

    assert env["COREPACK_HOME"] == "/opt/corepack"


def test_child_env_forwards_uv_python_install_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`child_env` preserves `UV_PYTHON_INSTALL_DIR` for the shared Python cache."""
    claude = pinned_clis.pinned_cli("claude-code")
    assert claude is not None
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", "/opt/uv-python")

    env = child_env(claude, tmp_path)

    assert env["UV_PYTHON_INSTALL_DIR"] == "/opt/uv-python"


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


def test_mise_dev_installs_no_vendor_cli() -> None:
    """Plan U9: a laptop never runs a vendor CLI; its lists are the main VM's
    rows in Cloud SQL, so dev installs nothing and puts nothing on PATH."""
    tasks = tomllib.loads((ROOT / "mise.toml").read_text())["tasks"]

    assert "clis" not in tasks
    assert "clis" not in tasks["dev"].get("depends", [])
    assert "tools/clis" not in tasks["dev"]["run"]


def _row_with_run(tmp_path: Path, run: str) -> Path:
    """A one-row file whose `run` table is *run*."""
    path = tmp_path / "rows.toml"
    path.write_text(
        '[[cli]]\nname = "x"\nversion = "1"\n'
        f'[cli.artifacts.{TARGET}]\nurl = "https://example.invalid/x"\n'
        f'digest = "sha256:{"0" * 64}"\nmember = "x"\n[cli.run]\n{run}'
    )
    return path


def test_a_run_row_that_escapes_home_or_takes_no_prompt_is_refused(
    tmp_path: Path,
) -> None:
    """Skills land inside HOME, and a one-shot run must carry the prompt."""
    with pytest.raises(ValueError, match="inside HOME"):
        load_rows(_row_with_run(tmp_path, 'skills_dir = "../x"\nargv = ["{prompt}"]\n'))
    with pytest.raises(ValueError, match="prompt"):
        load_rows(_row_with_run(tmp_path, 'skills_dir = "s"\nargv = ["run"]\n'))
    with pytest.raises(ValueError, match="traces must stay inside HOME"):
        load_rows(
            _row_with_run(
                tmp_path, 'skills_dir = "s"\nargv = ["{prompt}"]\ntraces = ["../*"]\n'
            )
        )


def test_codex_keeps_every_agents_rollout_as_a_trace() -> None:
    """Codex's row names where each agent's rollout lands under HOME."""
    codex = pinned_clis.pinned_cli("codex")
    assert codex is not None and codex.run is not None
    assert codex.run.traces == (".codex/sessions/**/*.jsonl",)
    assert (codex.run.harbor_agent, codex.run.harbor_logs) == ("codex", "sessions/run")


def test_a_harbor_logs_place_outside_the_agents_logs_is_refused(tmp_path: Path) -> None:
    """The trace is linked inside the Harbor agent's own logs folder, never above it."""
    with pytest.raises(ValueError, match="harbor_logs"):
        load_rows(
            _row_with_run(
                tmp_path,
                'skills_dir = "s"\nargv = ["{prompt}"]\nharbor_logs = "../x"\n',
            )
        )


def _runner_row(tmp_path: Path, run: str, *, artifacts: bool = False) -> Path:
    """A one-row file whose `run` table is *run*, with no artifacts unless asked."""
    path = tmp_path / "rows.toml"
    pinned = (
        f'[cli.artifacts.{TARGET}]\nurl = "https://example.invalid/x"\n'
        f'digest = "sha256:{"0" * 64}"\nmember = "x"\n'
        if artifacts
        else ""
    )
    path.write_text(f'[[cli]]\nname = "x"\nversion = "1"\n{pinned}[cli.run]\n{run}')
    return path


RUNNER = 'command = ["python", "-m", "runner"]\nskills_dir = "s"\n'


def test_a_runner_row_fetches_nothing_and_passes_the_prompt_in_a_file(
    tmp_path: Path,
) -> None:
    """The image holds a runner's interpreter and package, so its row pins no download;
    its prompt may reach it as a file, not only in argv."""
    (row,) = load_rows(_runner_row(tmp_path, RUNNER + 'argv = ["{prompt_file}"]\n'))

    assert row.artifacts == {}
    assert row.run is not None
    assert row.run.command == ("python", "-m", "runner")


def test_a_row_with_neither_a_download_nor_a_runner_is_refused(tmp_path: Path) -> None:
    """A vendor CLI's row names what to fetch; without it only a runner row is valid."""
    with pytest.raises(ValueError, match="no artifacts"):
        load_rows(_runner_row(tmp_path, 'skills_dir = "s"\nargv = ["{prompt}"]\n'))


def test_a_row_cannot_both_run_an_image_runner_and_pin_a_download(
    tmp_path: Path,
) -> None:
    """Which of the two runs would be a guess, so the row is refused."""
    with pytest.raises(ValueError, match="pins no artifacts"):
        load_rows(
            _runner_row(tmp_path, RUNNER + 'argv = ["{prompt_file}"]\n', artifacts=True)
        )


@pytest.mark.parametrize(
    "bad",
    [
        'command = "python"\n',
        "command = []\n",
        'command = ["python", 1]\n',
    ],
)
def test_a_runner_command_must_be_a_list_of_words(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError, match="command"):
        load_rows(
            _runner_row(
                tmp_path, f'{bad}skills_dir = "s"\nargv = ["{{prompt_file}}"]\n'
            )
        )


def test_a_trace_sibling_must_be_a_plain_file_name(tmp_path: Path) -> None:
    """Siblings are copied from beside the trace; a path could name another folder."""
    with pytest.raises(ValueError, match="harbor_siblings"):
        load_rows(
            _runner_row(
                tmp_path,
                RUNNER + 'argv = ["{prompt_file}"]\nharbor_siblings = ["../x"]\n',
            )
        )


def test_a_runner_row_is_skipped_by_install_check_and_verify(tmp_path: Path) -> None:
    """Install, check and verify work through downloads and `--version`: a row with
    neither is left to the image, and the rows beside it are still handled."""
    archives = {"codex": _tarball("codex-bin", b"#!/bin/sh\necho codex 1.0.0\n")}
    path = _rows_file(tmp_path, archives)
    path.write_text(
        path.read_text()
        + '[[cli]]\nname = "runner"\nversion = "1"\n[cli.run]\n'
        + RUNNER
        + 'argv = ["{prompt_file}"]\n'
    )
    rows = load_rows(path)
    dest, cache = tmp_path / "bin", tmp_path / "cache"

    installed = pinned_clis.install(
        rows, dest, cache=cache, target=TARGET, fetch=_fetcher(archives, [])
    )
    pinned_clis.verify(rows, cache=cache, fetch=_fetcher(archives, []))
    pinned_clis.check(rows, dest, home_base=tmp_path / "homes")

    assert [binary.name for binary in installed] == ["codex"]


def test_a_runner_row_resolves_to_its_command_on_path(monkeypatch, tmp_path) -> None:
    """There is no binary named for a runner row: it runs the interpreter its command
    names, found on PATH; one that is absent is no binary."""
    (row,) = load_rows(_runner_row(tmp_path, RUNNER + 'argv = ["{prompt_file}"]\n'))
    monkeypatch.setattr(pinned_clis, "PINNED_CLIS", (row,))
    monkeypatch.setattr(pinned_clis.shutil, "which", lambda name: f"/usr/bin/{name}")

    assert pinned_clis.plugin_binary("x") == Path("/usr/bin/python")

    monkeypatch.setattr(pinned_clis.shutil, "which", lambda _: None)

    assert pinned_clis.plugin_binary("x") is None


def test_langgraph_runs_harbors_runner_through_the_gateway_protocol() -> None:
    """The shipped langgraph row: Harbor's own runner, the Anthropic protocol (the
    proxy translates for any key), the three files it writes kept, and Harbor's
    langgraph agent converting them."""
    row = pinned_clis.pinned_cli("langgraph")
    assert row is not None and row.run is not None
    run = row.run

    assert row.artifacts == {}
    assert run.command == ("python", "-m", "harbor.agents.installed.langgraph_runner")
    assert run.api_key_env == "ANTHROPIC_API_KEY"
    assert (run.harbor_agent, run.harbor_source) == ("langgraph", "result.json")
    assert run.harbor_siblings == ("subagents.json", "summary.json")
    assert run.traces == ("harness-run/*.json",)
    assert pinned_clis.pinned_cli("langgraph") is row
    assert "langgraph" in pinned_clis.plugin_harnesses()


def test_a_runner_row_is_offered_only_to_a_skill_publishing_its_project() -> None:
    """Vendor CLIs run any skill; the graph runner needs its config published."""
    plain = ("SKILL.md", "VERSION", "scripts/run.py")
    graph = (*plain, "graph/langgraph.json", "graph/agent.py")

    assert "langgraph" not in pinned_clis.plugin_harnesses_for(plain)
    assert "codex" in pinned_clis.plugin_harnesses_for(plain)
    assert "langgraph" in pinned_clis.plugin_harnesses_for(graph)


def test_the_langgraph_row_names_the_harbor_release_it_runs() -> None:
    """The row's version is the Harbor release whose runner it starts."""
    from importlib.metadata import version

    row = pinned_clis.pinned_cli("langgraph")
    assert row is not None

    assert row.version == version("harbor")


def test_argv_names_the_files_and_provider_a_runner_is_given() -> None:
    """A runner's argv takes the project, the prompt file, the run folder and the
    provider the model is addressed in, as well as the model."""
    row = pinned_clis.pinned_cli("langgraph")
    assert row is not None and row.run is not None

    argv = row.run.argv_for(
        prompt="unused",
        model="claude-x",
        effort=None,
        values={
            "project": "/home/run/langgraph/graph",
            "prompt_file": "/home/run/prompt.txt",
            "run_dir": "/home/run/harness-run",
            "provider": "anthropic",
        },
    )

    assert argv[argv.index("--project-dir") + 1] == "/home/run/langgraph/graph"
    assert argv[argv.index("--instruction-file") + 1] == "/home/run/prompt.txt"
    assert argv[argv.index("--result-path") + 1] == "/home/run/harness-run/result.json"
    assert argv[argv.index("--subagents-path") + 1] == (
        "/home/run/harness-run/subagents.json"
    )
    assert argv[argv.index("--model") + 1] == "anthropic:claude-x"
    assert not any("{" in part for part in argv)


def test_a_placeholder_left_unfilled_is_refused() -> None:
    """A runner row that names a value the caller did not give fails before it runs."""
    row = pinned_clis.pinned_cli("langgraph")
    assert row is not None and row.run is not None

    with pytest.raises(ValueError, match="project"):
        row.run.argv_for(prompt="p", model="claude-x", effort=None)


def test_codex_runs_a_plugin_once_with_its_model_and_effort() -> None:
    """Codex's row renders the one-shot argv the plugin container runs."""
    codex = pinned_clis.pinned_cli("codex")
    assert codex is not None and codex.run is not None

    argv = codex.run.argv_for(prompt="Analyze.", model="gpt-6-luna", effort="high")

    assert argv == [
        "exec",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--json",
        "--model",
        "gpt-6-luna",
        "-c",
        "model_reasoning_effort=high",
        "--",
        "Analyze.",
    ]
    assert codex.run.argv_for(prompt="Analyze.", model="gpt-6-luna", effort=None)[
        -4:
    ] == ["--model", "gpt-6-luna", "--", "Analyze."]
    assert (codex.run.skills_dir, codex.run.api_key_env) == (
        ".agents/skills",
        "OPENAI_API_KEY",
    )


def test_only_rows_with_run_instructions_run_plugins() -> None:
    """Only shipped adapters with run instructions may run a plugin."""
    assert [row.name for row in PINNED_CLIS if row.run is not None] == [
        "codex",
        "agy",
        "claude-code",
        "grok",
        "langgraph",
        "opencode",
        "pi",
    ]


def test_a_cli_an_external_runner_installs_stays_out_of_the_app(tmp_path) -> None:
    """Only external plugins are offered an `external_only` row, and the app's images
    neither fetch it nor ask it for a version."""
    added = {"opencode", "pi"}
    assert added <= set(plugin_harnesses())
    in_app = pinned_clis.plugin_harnesses_for(())
    assert not added & set(in_app)
    assert (
        set(pinned_clis.plugin_harnesses_for((), external=True)) == set(in_app) | added
    )
    rows = [row for row in PINNED_CLIS if row.name in added]
    assert len(rows) == 2
    # Neither call may reach the network or a binary: nothing is at `tmp_path`.
    assert pinned_clis.install(rows, tmp_path, cache=tmp_path, target=TARGET) == []
    pinned_clis.check(rows, tmp_path, home_base=tmp_path)


def test_an_external_only_row_pins_no_artifact_and_a_vendor_row_still_must(
    tmp_path: Path,
) -> None:
    """The runner installs an external-only CLI, so its row names a version alone."""
    head = '[[cli]]\nname = "x"\nversion = "1.0.0"\n'
    artifact = (
        '[cli.artifacts.linux-x86_64]\nurl = "https://x.example/a"\n'
        f'digest = "sha256:{"0" * 64}"\n'
    )
    run = '[cli.run]\nskills_dir = "s"\nargv = ["{prompt}"]\n'
    path = tmp_path / "rows.toml"
    path.write_text(f"{head}{run}external_only = true\n")
    (row,) = load_rows(path)
    assert row.run is not None and row.run.external_only and not row.artifacts

    path.write_text(f"{head}{run}")
    with pytest.raises(ValueError, match="no artifacts"):
        load_rows(path)
    path.write_text(f"{head}{artifact}{run}external_only = true\n")
    with pytest.raises(ValueError, match="pins no artifacts"):
        load_rows(path)


def test_opencodes_gateway_config_names_every_effort_its_row_offers() -> None:
    """OpenCode drops an effort its model has no variant for, so each has one."""
    row = pinned_cli("opencode")
    assert row is not None and row.run is not None and "xhigh" in row.run.efforts
    (text,) = row.run.gateway_files.values()
    model = json.loads(text)["provider"]["ge-gateway"]["models"]["{model}"]
    assert model["reasoning"] is True
    assert model["variants"] == {
        level: {"reasoningEffort": level} for level in row.run.efforts
    }


def test_opencode_sessions_sharing_a_home_take_no_snapshots() -> None:
    """Its snapshot repository is under HOME, so parallel sessions share one lock."""
    row = pinned_cli("opencode")
    assert row is not None and row.run is not None
    (text,) = row.run.gateway_files.values()
    assert json.loads(text)["snapshot"] is False


def test_the_plugin_image_installs_every_row_with_run_instructions(
    tmp_path: Path, monkeypatch
) -> None:
    """A one-shot plugin's CLI that the base image does not bake still reaches the
    plugin image; a row with no run instructions stays out."""
    archives = {
        name: _tarball(f"{name}-bin", name.encode())
        for name in ("one-shot", "chat", "native")
    }
    path = _rows_file(tmp_path, archives)
    text = path.read_text().replace(
        'member = "one-shot-bin"',
        'member = "one-shot-bin"\n[cli.run]\nskills_dir = "s"\nargv = ["{prompt}"]',
    )
    path.write_text(
        text.replace(
            'member = "chat-bin"',
            'member = "chat-bin"\n[cli.run]\nskills_dir = "s"\nargv = ["{prompt}"]\n'
            'session_argv = ["--stream"]',
        )
    )
    cache = tmp_path / "cache"
    cache.mkdir()
    for blob in archives.values():  # verified downloads already in the image's cache
        (cache / f"sha256-{hashlib.sha256(blob).hexdigest()}").write_bytes(blob)
    dest = tmp_path / "bin"
    monkeypatch.setattr(pinned_clis, "current_platform", lambda: TARGET)

    pinned_clis.main(
        ["--rows", str(path), "--plugins", "install"]
        + ["--dest", str(dest), "--cache", str(cache)]
    )

    assert sorted(child.name for child in dest.iterdir() if child.name[0] != ".") == [
        "chat",
        "one-shot",
    ]
    dockerfile = (ROOT / "images/plugin-run/Dockerfile").read_text()
    assert dockerfile.count("pinned_clis --plugins ") == 2


def test_pinned_aliases_resolve_to_their_commands_and_listing_rows() -> None:
    """Harness aliases and unknown names resolve to the command's pinned row."""
    for command, harness in (
        ("codex", "codex"),
        ("agy", "antigravity-cli"),
        ("claude-code", "claude-code"),
        ("grok", "grok-build"),
    ):
        row = pinned_cli(harness)
        assert row is pinned_cli(command)
        assert row is not None and row.name == command
    assert pinned_cli("unknown-cli") is None
    assert plugin_harnesses() == (
        "codex",
        "antigravity-cli",
        "claude-code",
        "grok-build",
        "langgraph",
        "opencode",
        "pi",
    )
    for harness, listing in LISTING_ROWS.items():
        pinned = pinned_cli(harness)
        assert pinned is pinned_cli(listing.provider_id)
        if listing.kind is ListingKind.CLI:
            assert pinned is not None
        if pinned is not None:
            assert pinned.name == (listing.name or listing.provider_id)


def test_importing_the_pinned_rows_does_not_import_model_listing() -> None:
    """A fresh interpreter resolves aliases without ever importing `cli_listing`."""
    probe = (
        "import sys; from ge_core.pinned_clis import pinned_cli, plugin_harnesses; "
        "assert pinned_cli('antigravity-cli') is pinned_cli('agy') is not None; "
        "assert pinned_cli('unknown-cli') is None and plugin_harnesses(); "
        "assert 'ge_core.cli_listing' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_plugin_aliases_follow_the_pinned_run_registry(monkeypatch) -> None:
    """A new run's Harbor harness resolves without adding a listing row."""
    template = pinned_clis.pinned_cli("codex")
    assert template is not None and template.run is not None
    added = replace(
        template,
        name="new-command",
        run=replace(template.run, harbor_agent="new-harness"),
    )
    native_only = replace(added, name="native-command", run=None)
    monkeypatch.setattr(pinned_clis, "PINNED_CLIS", (added, native_only))

    assert pinned_clis.pinned_cli("new-command") is added
    assert pinned_clis.pinned_cli("new-harness") is added
    assert pinned_clis.pinned_cli("native-command") is native_only
    assert pinned_clis.pinned_cli("unknown-cli") is None
    assert pinned_clis.plugin_harnesses() == ("new-harness",)


@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("--config=x", None),
        ("gpt-6 luna", None),
        ("gpt-6-luna", 'high"\nsandbox_mode="danger-full-access'),
        ("gpt-6-luna", "-c"),
    ],
)
def test_a_model_or_effort_that_could_carry_a_flag_is_refused(model, effort):
    """A model or effort shaped like a CLI flag is refused before it reaches argv."""
    codex = pinned_clis.pinned_cli("codex")
    assert codex is not None and codex.run is not None
    with pytest.raises(ValueError, match="not a plain"):
        codex.run.argv_for(prompt="Analyze.", model=model, effort=effort)


def test_companion_archive_is_verified_installed_and_repaired(tmp_path: Path) -> None:
    """Separately released tool hosts retain their pinned names beside the CLI."""
    archives = {
        "fakecli": _tarball("fakecli-bin", b"cli"),
        "tool-host": _tarball("host-bin", b"host"),
    }
    path = _rows_file(tmp_path, {"fakecli": archives["fakecli"]})
    with path.open("a") as out:
        out.write(
            f"\n[cli.artifacts.{TARGET}.companions.tool-host]\n"
            'url = "https://example.invalid/tool-host.tar.gz"\n'
            f'digest = "sha256:{hashlib.sha256(archives["tool-host"]).hexdigest()}"\n'
            'member = "host-bin"\n'
        )
    rows = load_rows(path)
    dest, cache = tmp_path / "bin", tmp_path / "cache"
    calls = []
    for corrupt in (False, True):
        if corrupt:
            (dest / "tool-host").write_bytes(b"wrong")
        install(rows, dest, cache=cache, target=TARGET, fetch=_fetcher(archives, calls))
        assert (dest / "tool-host").read_bytes() == b"host"
    assert len(calls) == 2


def test_verify_rejects_a_corrupt_companion(tmp_path: Path) -> None:
    """Offline verification covers the host binary as well as its parent CLI."""
    from dataclasses import replace

    archives = {"fakecli": _tarball("fakecli-bin", b"cli"), "tool-host": b"corrupt"}
    row = load_rows(_rows_file(tmp_path, {"fakecli": archives["fakecli"]}))[0]
    host = pinned_clis.Artifact(
        url="https://example.invalid/tool-host.tar.gz",
        digest="sha256:" + "0" * 64,
        member="host",
    )
    row = replace(
        row,
        artifacts={
            TARGET: replace(row.artifacts[TARGET], companions={"tool-host": host})
        },
    )
    with pytest.raises(DigestMismatch, match="tool-host"):
        pinned_clis.verify(
            [row], cache=tmp_path / "cache", fetch=_fetcher(archives, [])
        )


def test_plugin_binary_prefers_base_only_for_one_shot(tmp_path, monkeypatch):
    """One-shot fallback and conversation startup share the installed CLI directory."""
    monkeypatch.setattr(pinned_clis, "CONVERSATION_CLI_DIR", tmp_path)
    monkeypatch.setattr(pinned_clis.shutil, "which", lambda _: None)
    assert pinned_clis.plugin_binary("claude-code") is None
    pinned = tmp_path / "claude-code"
    pinned.write_text("binary")
    assert pinned_clis.plugin_binary("claude-code") == pinned
    monkeypatch.setattr(pinned_clis.shutil, "which", lambda _: "/base/claude-code")
    assert pinned_clis.plugin_binary("claude-code") == Path("/base/claude-code")
    assert pinned_clis.plugin_binary("claude-code", conversational=True) == pinned
    pinned.unlink()
    assert pinned_clis.plugin_binary("claude-code", conversational=True) is None


def test_judge_minimum_env_is_the_pinned_row_and_its_artifacts():
    """A CLI judge's verifier env carries its pinned version and, keyed by `uname -m`,
    each Linux artifact it may be installed from; a routed judge carries nothing."""
    import json

    from ge_core.pinned_clis import judge_minimum_env, pinned_cli

    for judge in ("claude-code", "codex", "agy"):
        row = pinned_cli(judge)
        env = judge_minimum_env(judge)
        artifacts = json.loads(env.pop("REWARDKIT_JUDGE_MIN_ARTIFACTS"))
        assert env == {"REWARDKIT_JUDGE_MIN_VERSION": row.version}
        assert artifacts == {
            machine: {
                "url": row.artifacts[target].url,
                "digest": row.artifacts[target].digest,
                "member": row.artifacts[target].member,
            }
            for machine, target in (
                ("x86_64", "linux-x86_64"),
                ("aarch64", "linux-arm64"),
            )
        }
    assert judge_minimum_env("openrouter/some-model") == {}
    assert judge_minimum_env("") == {}


def test_an_artifact_without_a_member_or_for_another_os_is_not_offered(monkeypatch):
    """Only Linux archives with a named member can be installed in a grading
    container, so a bare binary or a darwin build never reaches it."""
    import json

    from ge_core import pinned_clis

    row = pinned_clis.pinned_cli("codex")
    linux = row.artifacts["linux-x86_64"]
    bare = pinned_clis.Artifact(url=linux.url, digest=linux.digest, member=None)
    odd = pinned_clis.PinnedCli(
        name="codex",
        version=row.version,
        artifacts={"linux-x86_64": linux, "linux-arm64": bare, "darwin-arm64": linux},
    )
    monkeypatch.setattr(pinned_clis, "PINNED_CLIS", (odd,))

    artifacts = json.loads(
        pinned_clis.judge_minimum_env("codex")["REWARDKIT_JUDGE_MIN_ARTIFACTS"]
    )

    assert list(artifacts) == ["x86_64"]


def test_every_cli_judge_selector_has_a_pinned_minimum():
    """Every CLI judge the API accepts has a pinned row to read its minimum from."""
    from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_VALUES
    from ge_core.pinned_clis import judge_minimum_env

    for judge in JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]:
        if "/" not in judge:
            assert judge_minimum_env(judge), f"{judge} has no pinned row"


def test_open_plain_file_reads_nested_regular_and_refuses_links_and_fifos(
    tmp_path: Path,
) -> None:
    """`open_plain_file` / `read_plain_bytes` walk unfollowed `dir_fd`s, open with
    `O_NOFOLLOW | O_NONBLOCK`, and refuse symlinks, FIFOs, escapes, and oversize."""
    import os

    from ge_core.pinned_clis import open_plain_file, read_plain_bytes

    root = tmp_path / "home"
    nested = root / ".codex"
    nested.mkdir(parents=True)
    target = nested / "auth.json"
    target.write_bytes(b'{"ok": true}')

    assert read_plain_bytes(root, target) == b'{"ok": true}'
    assert open_plain_file(root, Path(".codex/auth.json")) is None
    assert read_plain_bytes(root, target, max_bytes=12) == b'{"ok": true}'
    assert read_plain_bytes(root, target, max_bytes=4) is None

    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    assert open_plain_file(root, outside) is None
    assert open_plain_file(root, root / "../outside.txt") is None
    assert open_plain_file(root, Path("../outside.txt")) is None
    assert open_plain_file(root, root) is None

    leaf_link = nested / "link.json"
    leaf_link.symlink_to(outside)
    assert open_plain_file(root, leaf_link) is None

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "auth.json").write_text("secret")
    linked_dir = root / "linked"
    linked_dir.symlink_to(outside_dir)
    assert open_plain_file(root, linked_dir / "auth.json") is None

    linked_root = tmp_path / "linked-home"
    linked_root.symlink_to(root)
    assert open_plain_file(linked_root, linked_root / ".codex/auth.json") is None

    fifo = nested / "pipe.json"
    os.mkfifo(fifo)
    assert open_plain_file(root, fifo) is None
    assert read_plain_bytes(root, fifo, max_bytes=64) is None


def test_read_plain_bytes_refuses_file_growing_past_max_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`read_plain_bytes` enforces `max_bytes` on the read even if `fstat` was small."""
    import os

    from ge_core.pinned_clis import read_plain_bytes

    root = tmp_path / "home"
    root.mkdir()
    target = root / "auth.json"
    target.write_bytes(b"1234567890")
    real_fstat = os.fstat

    class _SmallStat:
        """Pretend `st_size` was below `max_bytes` before concurrent growth."""

        def __init__(self, inner: os.stat_result) -> None:
            """Wrap an `os.stat_result` with a smaller `st_size`."""
            self.st_mode = inner.st_mode
            self.st_size = 2

    monkeypatch.setattr(os, "fstat", lambda fd: _SmallStat(real_fstat(fd)))
    assert read_plain_bytes(root, target, max_bytes=4) is None
