"""Managed builds execute only backend wheels admitted by exact artifact hashes."""

import hashlib
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from test_build_batch_runner_image_script import _load, _repo

from ge_cli_core.harbor.pin import HarborPin
from scripts.repo_scans import scanned_files

#: The backend pins the toolchain test reads (grammar: `scripts/repo_scans.py`).
SCANS = ("images/batch-runner/build-backends/*.txt",)


@pytest.fixture
def trusted_wheelhouse(tmp_path):
    """Write a backend wheel and stage it in the trusted wheelhouse by copy."""
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    wheel = incoming / "fixture_backend-1.0-py3-none-any.whl"
    code = """import pathlib,tomllib,zipfile

def get_requires_for_build_wheel(config_settings=None):
    return []

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    project=tomllib.loads(pathlib.Path("pyproject.toml").read_text())["project"]
    name=project["name"].replace("-","_")
    dist=f"{name}-1.0.dist-info"
    filename=f"{name}-1.0-py3-none-any.whl"
    with zipfile.ZipFile(pathlib.Path(wheel_directory)/filename,"w") as z:
        z.writestr(name+"/__init__.py",'BACKEND="verified-1.0"')
        z.writestr(dist+"/METADATA",
                   f"Metadata-Version: 2.1\\nName: {name}\\nVersion: 1.0\\n")
        z.writestr(dist+"/WHEEL",
                   "Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
        z.writestr(dist+"/RECORD","")
    return filename

build_editable=build_wheel
get_requires_for_build_editable=get_requires_for_build_wheel
"""
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("fixture_backend.py", code)
        archive.writestr(
            "fixture_backend-1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: fixture-backend\nVersion: 1.0\n",
        )
        archive.writestr(
            "fixture_backend-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr("fixture_backend-1.0.dist-info/RECORD", "")
    lock = tmp_path / "backends.txt"
    lock.write_text(
        "fixture-backend==1.0 --hash=sha256:"
        + hashlib.sha256(wheel.read_bytes()).hexdigest()
        + "\n"
    )
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    shutil.copy2(wheel, trusted / wheel.name)
    return trusted, wheel, lock


def project(path: Path, name: str):
    """Require a compatible backend range, whose permitted bytes come from toolchain."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "pyproject.toml").write_text(
        f'[project]\nname="{name}"\nversion="1.0"\nrequires-python=">=3.12"\n[build-system]\nrequires=["fixture-backend>=1,<2"]\nbuild-backend="fixture_backend"\n'
    )


def test_managed_probe_and_private_wheels_execute_the_staged_backend(
    tmp_path, monkeypatch, trusted_wheelhouse
):
    """Frozen workspace setup and pinned fork builds use the staged backend."""
    trusted, _, _ = trusted_wheelhouse
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "empty-cache"))
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.setenv("UV_HTTP_RETRIES", "0")
    monkeypatch.setenv("UV_DEFAULT_INDEX", "http://127.0.0.1:1/untrusted-index")
    fork = _repo(tmp_path)
    project(fork, "harbor")
    project(fork / "packages/rewardkit", "harbor-rewardkit")
    subprocess.run(["git", "add", "."], cwd=fork, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "private fixture"], cwd=fork, check=True
    )
    sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=fork, text=True
    ).strip()
    monkeypatch.setenv("GE_RUNNER_BUILD_BACKENDS", str(trusted))
    output = tmp_path / "wheels"
    output.mkdir()
    _load().stage_harbor_wheels(HarborPin("git", None, str(fork), sha), output)
    for name in ("harbor", "harbor_rewardkit"):
        with zipfile.ZipFile(output / f"{name}-1.0-py3-none-any.whl") as archive:
            assert archive.read(name + "/__init__.py") == b'BACKEND="verified-1.0"'
    workspace = tmp_path / "workspace"
    project(workspace, "ge-core")
    monkeypatch.setenv("UV_NO_INDEX", "1")
    monkeypatch.setenv("UV_FIND_LINKS", str(trusted))
    subprocess.run(["uv", "lock"], cwd=workspace, check=True, capture_output=True)
    caller_environment = tmp_path / "caller-venv"
    with monkeypatch.context() as probe:
        probe.setenv("UV_PROJECT_ENVIRONMENT", str(caller_environment))
        probe_environment = dict(os.environ)
    probe_environment.pop("PYTHONPATH", None)
    # The gate passes a host checkout venv; the managed probe binds a container venv.
    # Without this pop, uv creates caller-venv and fails the assertion below.
    probe_environment.pop("UV_PROJECT_ENVIRONMENT", None)
    result = subprocess.run(
        [
            "uv",
            "run",
            "--frozen",
            "--no-dev",
            "--no-index",
            "--find-links",
            str(trusted),
            "python",
            "-c",
            "import ge_core;print(ge_core.BACKEND)",
        ],
        cwd=workspace,
        env=probe_environment,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "verified-1.0"
    assert not caller_environment.exists()
    assert (workspace / ".venv" / "pyvenv.cfg").is_file()
    from ge_core import runner_code

    monkeypatch.setattr(runner_code, "uv_export", lambda *args, **kwargs: "")
    project(workspace / "packages/ge-core", "ge-core")
    code_wheels = tmp_path / "code-wheels"
    code_wheels.mkdir()
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "workspace-empty-cache"))
    wheels = runner_code.build_wheels(workspace, code_wheels)
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0].path) as archive:
        assert archive.read("ge_core/__init__.py") == b'BACKEND="verified-1.0"'


def _uv_install(
    target: Path, wheelhouse: Path, lock: Path
) -> subprocess.CompletedProcess[str]:
    """Install the lock's backend wheels offline with the toolchain's hash check."""
    return subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--target",
            str(target),
            "--no-index",
            "--find-links",
            str(wheelhouse),
            "--no-deps",
            "--require-hashes",
            "--only-binary",
            ":all:",
            "--requirement",
            str(lock),
        ],
        capture_output=True,
        text=True,
    )


def test_the_toolchain_pins_every_backend_wheel() -> None:
    """The toolchain installs only backend wheels pinned by sha256 in the locks."""
    root = Path(__file__).resolve().parents[3]
    toolchain = (root / "infra/runner-builder/toolchain.Dockerfile").read_text()
    uncommented = "\n".join(
        line for line in toolchain.splitlines() if not line.lstrip().startswith("#")
    )
    wheelhouse = [
        " ".join(step.replace("\\\n", " ").split())
        for step in re.split(r"(?m)^RUN ", uncommented)[1:]
        if "pip download" in step
    ]
    assert len(wheelhouse) == 1
    assert "--require-hashes" in wheelhouse[0]
    assert "--only-binary=:all:" in wheelhouse[0]
    assert "--dest /opt/ge/build-backend-wheels" in wheelhouse[0]
    assert "build-backends/*.txt" in wheelhouse[0]
    for pin_file in scanned_files(root, SCANS, untracked=True):
        bodies = (
            pin.split("#", 1)[0].strip()
            for pin in pin_file.read_text().replace("\\\n", " ").splitlines()
        )
        assert all("--hash=sha256:" in body for body in bodies if body)


def test_a_hash_checked_install_refuses_backend_bytes_outside_lock(
    tmp_path, monkeypatch, trusted_wheelhouse
):
    """A hash-checked install refuses a substituted backend wheel."""
    _, wheel, lock = trusted_wheelhouse
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "intact-cache"))
    intact = _uv_install(tmp_path / "intact", wheel.parent, lock)
    assert intact.returncode == 0, intact.stderr
    assert (tmp_path / "intact" / "fixture_backend.py").is_file()
    with zipfile.ZipFile(wheel) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    entries["fixture_backend.py"] = entries["fixture_backend.py"].replace(
        b'BACKEND="verified-1.0"', b'BACKEND="tampered-1.0"'
    )
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    # uv reuses a cached wheel, so the refusal needs a cache that never saw it.
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "refused-cache"))
    refused = _uv_install(tmp_path / "refused", wheel.parent, lock)
    assert refused.returncode != 0
    assert "hash" in refused.stderr.lower()
    assert not (tmp_path / "refused" / "fixture_backend.py").exists()


def test_missing_trusted_backend_never_queries_available_untrusted_index(
    tmp_path, monkeypatch, trusted_wheelhouse
):
    """An incomplete trusted wheelhouse refuses instead of using an index backend."""
    import http.server
    import threading

    trusted, _, _ = trusted_wheelhouse
    requests = []

    class Index(http.server.BaseHTTPRequestHandler):
        """Offer a backend candidate while recording every attempted index lookup."""

        def do_GET(self):
            """Any request would cross the immutable toolchain artifact boundary."""
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(
                b'<a href="fixture_backend-1.0-py3-none-any.whl">backend</a>'
            )

        def log_message(self, *args):
            """Keep fixture transport output out of test logs."""

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Index)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for wheel in trusted.glob("*.whl"):
            wheel.unlink()
        monkeypatch.setenv("GE_RUNNER_BUILD_BACKENDS", str(trusted))
        monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "new-cache"))
        monkeypatch.setenv("UV_DEFAULT_INDEX", f"http://127.0.0.1:{server.server_port}")
        fork = _repo(tmp_path)
        project(fork, "harbor")
        project(fork / "packages/rewardkit", "harbor-rewardkit")
        subprocess.run(["git", "add", "."], cwd=fork, check=True)
        subprocess.run(
            ["git", "commit", "--quiet", "-m", "private fixture"], cwd=fork, check=True
        )
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=fork, text=True
        ).strip()
        output = tmp_path / "wheels"
        output.mkdir()
        with pytest.raises(subprocess.CalledProcessError):
            _load().stage_harbor_wheels(HarborPin("git", None, str(fork), sha), output)
        assert requests == []
        assert list(output.glob("*.whl")) == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
