"""Reject provenance drift and accidental context expansion before image builds."""

import base64
import errno
import hashlib
import io
import json
import stat
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.trace_studio_spike import prepare_image


def test_build_credential_checks_require_actual_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every exact protected path must produce genuine missing-file metadata."""
    observed = []

    def metadata(path: Path) -> None:
        """Observe exact paths while returning actual missing-file metadata."""
        observed.append(str(path))
        raise FileNotFoundError(errno.ENOENT, "missing")

    monkeypatch.setattr(Path, "lstat", metadata)
    prepare_image.verify_credential_absence()
    assert set(observed) == {
        "/app/.env",
        "/.env",
        "/var/run/secrets",
        "/root/.config/gcloud/application_default_credentials.json",
        "/tmp/trace-studio-home/.config/gcloud/application_default_credentials.json",
    }
    assert len(observed) == 5


@pytest.mark.parametrize(
    "failure",
    [
        None,
        PermissionError(errno.EACCES, "denied"),
        OSError(errno.EIO, "invalid"),
        FileNotFoundError(errno.EACCES, "denied"),
    ],
)
def test_build_refuses_present_or_inaccessible_credential(
    monkeypatch: pytest.MonkeyPatch, failure: OSError | None
) -> None:
    """A present or inaccessible credential cannot become an absence claim."""

    def metadata(path: Path) -> SimpleNamespace:
        """Return metadata only for the exact protected root credential path."""
        if str(path) == "/root/.config/gcloud/application_default_credentials.json":
            if failure:
                raise failure
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o600)
        raise FileNotFoundError(errno.ENOENT, "missing")

    monkeypatch.setattr(Path, "lstat", metadata)
    with pytest.raises((ValueError, OSError)):
        prepare_image.verify_credential_absence()


def test_disposable_image_finishes_as_fixed_nonroot_user() -> None:
    """The final image identity must be mapped nonroot before runtime entry."""
    dockerfile = Path(__file__).with_name("Dockerfile.phase2").read_text()
    users = [line for line in dockerfile.splitlines() if line.startswith("USER ")]
    assert users[-1] == "USER 65534:65534"


@pytest.mark.parametrize("unexpected", [False, True])
def test_root_verifier_accepts_only_known_disposable_root_home(
    monkeypatch: pytest.MonkeyPatch, unexpected: bool
) -> None:
    """Only reviewed root-home metadata permits removal of the exact /root tree."""

    def metadata(path: Path) -> SimpleNamespace:
        """Describe the disposable root directory and one harmless shell dotfile."""
        if str(path) == "/root":
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700)
        if str(path) == "/root/.bashrc":
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o644)
        raise FileNotFoundError(errno.ENOENT, "missing")

    def entries(path: Path):
        """Expose either the reviewed dotfile or an unknown root-home item."""
        assert str(path) == "/root"
        return iter([Path("/root/unexpected" if unexpected else "/root/.bashrc")])

    monkeypatch.setattr(prepare_image.os, "geteuid", Mock(return_value=0))
    monkeypatch.setattr(
        prepare_image,
        "__file__",
        "/context/source/scripts/trace_studio_spike/prepare_image.py",
    )
    checked_context = Mock()
    monkeypatch.setattr(prepare_image, "verify_context", checked_context)
    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(Path, "iterdir", entries)
    if unexpected:
        with pytest.raises(ValueError, match="unreviewed root-home"):
            prepare_image.verify_root_home()
    else:
        prepare_image.verify_root_home()
    checked_context.assert_called_once_with(Path("/context"))


@pytest.mark.parametrize("identity", [0, 65534])
def test_root_verifier_refuses_host_or_nonroot_invocation(
    monkeypatch: pytest.MonkeyPatch, identity: int
) -> None:
    """A host script location or nonroot identity cannot authorize root removal."""
    monkeypatch.setattr(prepare_image.os, "geteuid", Mock(return_value=identity))
    if identity:
        monkeypatch.setattr(
            prepare_image,
            "__file__",
            "/context/source/scripts/trace_studio_spike/prepare_image.py",
        )
    with pytest.raises(ValueError, match="trusted root build"):
        prepare_image.verify_root_home()


@pytest.mark.parametrize(
    "failure",
    [
        None,
        PermissionError(errno.EACCES, "denied"),
        FileNotFoundError(errno.ENOENT, "missing"),
    ],
)
def test_root_absence_requires_genuine_missing_metadata(
    monkeypatch: pytest.MonkeyPatch, failure: OSError | None
) -> None:
    """Post-removal root existence or inaccessibility cannot pass final validation."""
    monkeypatch.setattr(
        Path,
        "lstat",
        Mock(side_effect=failure, return_value=SimpleNamespace(st_mode=stat.S_IFDIR)),
    )
    if isinstance(failure, FileNotFoundError) and failure.errno == errno.ENOENT:
        prepare_image.verify_root_absent()
    else:
        with pytest.raises((OSError, ValueError)):
            prepare_image.verify_root_absent()


def tar_bytes(name: str, content: bytes, *, symlink: bool = False) -> bytes:
    """Create one archive member for hash and file-type checks."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        member = tarfile.TarInfo(name)
        member.size = len(content)
        if symlink:
            member.type = tarfile.SYMTYPE
            member.linkname = "/etc/passwd"
        archive.addfile(member, io.BytesIO(content))
    return stream.getvalue()


def test_archive_rejects_replaced_asset() -> None:
    """An official-looking archive cannot replace an independently pinned asset."""
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        prepare_image.archive_files(tar_bytes("asset", b"changed"), {"asset": "0" * 64})


def test_archive_rejects_symlink() -> None:
    """Archive extraction never follows an asset symlink."""
    with pytest.raises(ValueError, match="regular archive member"):
        prepare_image.archive_files(
            tar_bytes("asset", b"", symlink=True), {"asset": ""}
        )


def test_checked_bytes_rejects_symlink_and_hardlink(tmp_path: Path) -> None:
    """Mutable aliases never qualify as trusted input files."""
    path = tmp_path / "asset"
    path.write_bytes(b"original")
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    with pytest.raises(ValueError, match="independent regular file"):
        prepare_image.checked_bytes(alias)
    alias.unlink()
    alias.hardlink_to(path)
    with pytest.raises(ValueError, match="independent regular file"):
        prepare_image.checked_bytes(path)


def test_context_rejects_scratch_even_with_valid_source(tmp_path: Path) -> None:
    """Unexpected scratch or secrets refuse the context before package install."""
    (tmp_path / "provenance").mkdir()
    (tmp_path / "asset").write_bytes(b"trusted")
    (tmp_path / "provenance/context.json").write_text(
        json.dumps({"files": {"asset": hashlib.sha256(b"trusted").hexdigest()}})
    )
    prepare_image.verify_context(tmp_path)
    (tmp_path / ".env").write_text("unexpected")
    with pytest.raises(ValueError, match="unexpected files"):
        prepare_image.verify_context(tmp_path)
    (tmp_path / ".env").unlink()
    (tmp_path / "scratch").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="unexpected files"):
        prepare_image.verify_context(tmp_path)


def test_base_dependency_drift_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The immutable base must actually contain the recorded GE package pins."""
    monkeypatch.setattr(
        prepare_image.importlib.metadata, "version", Mock(return_value="0")
    )
    with pytest.raises(ValueError, match="fastapi==0.163.2"):
        prepare_image.verify_base({"base": {"python_packages": {"fastapi": "0.163.2"}}})


def test_installed_debian_dependency_drift_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolved transitive library cannot silently replace the exact package pin."""
    monkeypatch.setattr(
        prepare_image.subprocess, "check_output", Mock(return_value="0")
    )
    with pytest.raises(ValueError, match="installed Debian package differs: tmux"):
        prepare_image.verify_installed(
            {
                "base": {"python_packages": {}},
                "debian": {"packages": [{"name": "tmux", "version": "3.5a-3"}]},
            }
        )


def test_preparation_copies_only_verified_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage verified source and assets without repository secrets or scratch."""
    repo = tmp_path / "repo"
    spike = repo / prepare_image.SPIKE
    spike.mkdir(parents=True)
    (repo / ".env").write_text("never copy")
    (spike / "scratch.log").write_text("never copy")
    (spike / "relay.py").write_bytes(b"trusted relay")
    (spike / "Dockerfile.phase2").write_bytes(b"FROM pinned")
    tts = tar_bytes("plugin/src/trace_to_skill/example.py", b"trusted tts")
    xterm = tar_bytes("package/lib/xterm.js", b"trusted xterm")
    tarball = tmp_path / "xterm.tgz"
    tarball.write_bytes(xterm)
    manifest = {
        "tts": {
            "prefix": "plugin/",
            "commit": "commit",
            "archive_sha256": hashlib.sha256(tts).hexdigest(),
            "files": {
                "src/trace_to_skill/example.py": hashlib.sha256(
                    b"trusted tts"
                ).hexdigest()
            },
        },
        "xterm": {
            "sha256": hashlib.sha256(xterm).hexdigest(),
            "integrity": "sha512-"
            + base64.b64encode(hashlib.sha512(xterm).digest()).decode(),
            "files": {
                "package/lib/xterm.js": hashlib.sha256(b"trusted xterm").hexdigest()
            },
        },
        "debian": {"packages": []},
    }
    (spike / "phase2-assets.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(
        prepare_image, "SOURCE_FILES", ("relay.py", "phase2-assets.json")
    )
    monkeypatch.setattr(prepare_image.subprocess, "run", Mock())
    monkeypatch.setattr(
        prepare_image.subprocess,
        "check_output",
        Mock(side_effect=["source-commit\n", tts]),
    )
    output = tmp_path / "context"
    prepare_image.prepare_context(repo, tmp_path, tarball, tmp_path, output)
    prepare_image.verify_context(output)
    assert {
        str(path.relative_to(output)) for path in output.rglob("*") if path.is_file()
    } == {
        "source/scripts/trace_studio_spike/relay.py",
        "source/scripts/trace_studio_spike/phase2-assets.json",
        "Dockerfile.phase2",
        "tts/src/trace_to_skill/example.py",
        "assets/xterm.js",
        "provenance/context.json",
    }
    assert (output / "tts/src/trace_to_skill/example.py").read_bytes() == b"trusted tts"
    assert (output / "assets/xterm.js").read_bytes() == b"trusted xterm"


def test_disposable_root_removal_is_bracketed_by_both_verifiers() -> None:
    """The single build RUN must prove layout before removal and absence after."""
    dockerfile = Path(__file__).with_name("Dockerfile.phase2").read_text()
    lines = dockerfile.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("RUN "))
    end = next(i for i in range(start, len(lines)) if not lines[i].endswith("\\"))
    run = " ".join(line.removesuffix("\\").strip() for line in lines[start : end + 1])
    steps = [step.strip() for step in run.split("&&")]
    before = [i for i, step in enumerate(steps) if step.endswith("--verify-root-home")]
    removal = [i for i, step in enumerate(steps) if step == "rm -rf -- /root"]
    after = [i for i, step in enumerate(steps) if step.endswith("--verify-root-absent")]
    assert len(before) == len(removal) == len(after) == 1
    assert before[0] < removal[0] < after[0]
    assert end < lines.index("USER 65534:65534")


@pytest.mark.parametrize(
    "unexpected", [None, "/root/.cache", "/root/.local", "/root/.local/state"]
)
def test_root_verifier_checks_each_reviewed_nested_directory(
    monkeypatch: pytest.MonkeyPatch, unexpected: str | None
) -> None:
    """A nested unknown entry must prevent authorization of root-home removal."""
    layout = {
        "/root": [".cache", ".local"],
        "/root/.cache": ["uv"],
        "/root/.local": ["state"],
        "/root/.local/state": ["gh"],
    }
    directories = set(layout) | {"/root/.cache/uv", "/root/.local/state/gh"}

    def metadata(path: Path) -> SimpleNamespace:
        """Expose only reviewed directories, not credential contents."""
        if str(path) in directories:
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700)
        raise FileNotFoundError(errno.ENOENT, "missing")

    def entries(path: Path):
        """Return the exact fixture layout, optionally with one foreign child."""
        names = layout[str(path)]
        if str(path) == unexpected:
            names = [*names, "unexpected"]
        return iter(path / name for name in names)

    monkeypatch.setattr(prepare_image.os, "geteuid", Mock(return_value=0))
    monkeypatch.setattr(
        prepare_image,
        "__file__",
        "/context/source/scripts/trace_studio_spike/prepare_image.py",
    )
    monkeypatch.setattr(prepare_image, "verify_context", Mock())
    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(Path, "iterdir", entries)
    if unexpected is None:
        prepare_image.verify_root_home()
    else:
        with pytest.raises(ValueError, match="unreviewed root-home entry"):
            prepare_image.verify_root_home()
