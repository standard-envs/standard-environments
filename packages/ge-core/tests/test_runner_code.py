"""Per-job runner code: the wheels a worker ships and the bootstrap that
installs them on the VM before the phase module starts."""

from __future__ import annotations

import hashlib
import subprocess
import zipfile
from pathlib import Path

import pytest

from ge_core import runner_bootstrap
from ge_core.adapters.gcs_storage import _key_for as gcs_key
from ge_core.runner_bootstrap import (
    CODE_STORE_ENV,
    CODE_WHEELS_ENV,
    BootstrapError,
    cas_key,
    install,
    parse_wheels,
)
from ge_core.runner_code import build_wheels, execution_members
from ge_core.runner_contract import repo_root

DIGEST = "sha256:" + "ab" * 32
WHEEL = "ge_core-0.1.0-py3-none-any.whl"


@pytest.fixture(autouse=True)
def _clear_runner_code_settings():
    """Prebuilt-wheel settings must not leak into another provider's tests."""
    from ge_core.config import get_settings
    from ge_core.runner_code import process_wheels

    get_settings.cache_clear()
    process_wheels.cache_clear()
    yield
    get_settings.cache_clear()
    process_wheels.cache_clear()


def test_the_bootstrap_reads_the_key_the_cas_adapter_writes() -> None:
    assert cas_key("", DIGEST) == gcs_key(DIGEST)
    assert cas_key("inputs", DIGEST) == f"inputs/{gcs_key(DIGEST)}"


def test_wheel_entries_parse_from_the_env_the_runner_writes() -> None:
    value = f"{WHEEL}={DIGEST} ge_cloud_run_identity-0.1.0-py3-none-any.whl={DIGEST}"
    assert parse_wheels(value) == [
        (WHEEL, DIGEST),
        ("ge_cloud_run_identity-0.1.0-py3-none-any.whl", DIGEST),
    ]


@pytest.mark.parametrize(
    "value",
    ["", f"../evil.whl={DIGEST}", f"{WHEEL}=sha256:short", f"{WHEEL}", "x.tar.gz=1"],
)
def test_a_malformed_wheel_list_never_reaches_pip(value: str) -> None:
    with pytest.raises(BootstrapError):
        parse_wheels(value)


def test_a_wheel_whose_bytes_differ_from_its_digest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner_bootstrap, "_reader", lambda store: lambda d: b"x")
    monkeypatch.setattr(
        runner_bootstrap.subprocess,
        "run",
        lambda *a, **k: pytest.fail("pip ran on unverified bytes"),
    )
    with pytest.raises(BootstrapError, match="in the store, not"):
        install("gs://bucket", [(WHEEL, DIGEST)], tmp_path)


def test_verified_wheels_are_installed_without_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"PK\x03\x04 a built ge-core wheel"
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    ran: list[list[str]] = []
    monkeypatch.setattr(runner_bootstrap, "_reader", lambda store: lambda d: data)
    monkeypatch.setattr(
        runner_bootstrap.subprocess, "run", lambda argv, **k: ran.append(argv)
    )

    install("gs://bucket", [(WHEEL, digest)], tmp_path)

    [argv] = ran
    assert argv[1:4] == ["-m", "pip", "install"]
    assert "--no-deps" in argv and "--no-index" in argv
    assert argv[-1] == str(tmp_path / WHEEL)
    assert (tmp_path / WHEEL).read_bytes() == data


@pytest.mark.parametrize("store", ["file:///tmp/cas", "s3://retired-bucket/prefix"])
def test_an_unknown_store_scheme_is_refused(store: str) -> None:
    """Only `gs://` stores exist since the AWS Batch lane's S3 CAS was retired."""
    with pytest.raises(BootstrapError, match="unsupported"):
        runner_bootstrap._reader(store)


def test_the_bootstrap_fails_before_exec_when_the_worker_sent_no_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(CODE_WHEELS_ENV, raising=False)
    monkeypatch.setenv(CODE_STORE_ENV, "gs://bucket")
    monkeypatch.setattr(
        runner_bootstrap.os, "execv", lambda *a: pytest.fail("exec without code")
    )
    with pytest.raises(BootstrapError, match="names no wheels"):
        runner_bootstrap.main(["ge_core.gcp_batch.runner"])


def test_the_bootstrap_uses_only_the_image_toolchain() -> None:
    """It runs before ge-core exists on the VM, so it may import no ge_core."""
    source = Path(runner_bootstrap.__file__).read_text()
    assert "ge_core" not in "".join(
        line
        for line in source.splitlines()
        if line.lstrip().startswith(("import", "from"))
    )


def test_execution_members_are_ge_core_and_its_workspace_dependencies() -> None:
    """Per-job wheels stage execution dependencies, never the application services."""
    root = repo_root()
    assert root is not None
    assert execution_members(root) == (
        "packages/ge-core",
        "packages/ge-cli-core",
        "packages/ge-cloud-run-identity",
    )


def test_the_worker_ships_a_wheel_that_carries_the_runner(tmp_path: Path) -> None:
    """Built from this checkout the way a worker builds it at its first launch."""
    root = repo_root()
    assert root is not None
    wheels = build_wheels(root, tmp_path)

    by_name = {w.filename.split("-", 1)[0]: w for w in wheels}
    assert set(by_name) == {"ge_core", "ge_cloud_run_identity", "standardenvs_core"}
    core = by_name["ge_core"]
    assert core.digest == "sha256:" + hashlib.sha256(core.path.read_bytes()).hexdigest()
    names = zipfile.ZipFile(core.path).namelist()
    assert "ge_core/gcp_batch/runner.py" in names
    assert "ge_core/aws_batch/runner.py" not in names
    assert "ge_cloud_run_identity" in by_name
    for wheel in wheels:
        with zipfile.ZipFile(wheel.path) as archive:
            packages = {
                name.split("/", 1)[0]
                for name in archive.namelist()
                if not name.split("/", 1)[0].endswith(".dist-info")
            }
        assert packages <= {"ge_core", "ge_cli_core", "ge_cloud_run_identity"}
        assert not packages & {"ge_api", "ge_worker", "ge_orchestrator", "ge_hosted"}


def test_a_failing_wheel_build_is_reported_as_unavailable_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from ge_core import runner_code

    def broken(root: Path, out_dir: Path):
        raise subprocess.CalledProcessError(2, ["uv", "build"])

    monkeypatch.setattr(runner_code, "build_wheels", broken)
    runner_code.process_wheels.cache_clear()
    try:
        with pytest.raises(runner_code.CodeBundleUnavailable, match="wheels failed"):
            runner_code.process_wheels()
    finally:
        runner_code.process_wheels.cache_clear()


def test_a_failing_wheel_build_leaves_no_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import tempfile

    from ge_core import runner_code

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def broken(root: Path, out_dir: Path):
        (out_dir / "ge_core-0.1.0-py3-none-any.whl").write_bytes(b"partial")
        raise subprocess.CalledProcessError(2, ["uv", "build"])

    monkeypatch.setattr(runner_code, "build_wheels", broken)
    runner_code.process_wheels.cache_clear()
    try:
        with pytest.raises(runner_code.CodeBundleUnavailable):
            runner_code.process_wheels()
    finally:
        runner_code.process_wheels.cache_clear()

    assert list(tmp_path.glob("ge-runner-code-*")) == []


def test_built_wheels_live_until_the_process_exits_then_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cached wheels are read on every ship, so they are removed at exit."""
    import atexit
    import tempfile

    from ge_core import runner_code

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    at_exit: list = []
    monkeypatch.setattr(
        atexit, "register", lambda fn, *a, **k: at_exit.append((fn, a, k))
    )

    def built(root: Path, out_dir: Path) -> tuple:
        (out_dir / WHEEL).write_bytes(b"core")
        return ()

    monkeypatch.setattr(runner_code, "build_wheels", built)
    runner_code.process_wheels.cache_clear()
    try:
        runner_code.process_wheels()
    finally:
        runner_code.process_wheels.cache_clear()
    assert [p.name for p in tmp_path.glob("ge-runner-code-*/*")] == [WHEEL]

    for fn, args, kwargs in at_exit:
        fn(*args, **kwargs)
    assert list(tmp_path.glob("ge-runner-code-*")) == []


def _prebuilt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **names: bytes) -> Path:
    """A deployed image's wheel directory, as `write_manifest` lays it out."""
    from ge_core import runner_code
    from ge_core.config import get_settings

    wheels = tmp_path / "runner-code"
    wheels.mkdir()
    built = []
    for filename, body in names.items():
        path = wheels / filename
        path.write_bytes(body)
        built.append(
            runner_code.CodeWheel(
                filename=filename,
                digest="sha256:" + hashlib.sha256(body).hexdigest(),
                path=path,
            )
        )
    runner_code.write_manifest(built, wheels)
    monkeypatch.setenv("GE_RUNNER__CODE_WHEELS_DIR", str(wheels))
    get_settings.cache_clear()
    runner_code.process_wheels.cache_clear()
    return wheels


def test_a_deployed_worker_ships_the_wheels_its_image_carries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image has no `.git`, so the wheels built with it are the code."""
    import subprocess

    from ge_core import runner_code

    _prebuilt(
        tmp_path,
        monkeypatch,
        **{WHEEL: b"core", "ge_cloud_run_identity-0.1.0-py3-none-any.whl": b"id"},
    )

    def no_build(*_a, **_k):
        raise AssertionError("a deployed worker must not build from a checkout")

    monkeypatch.setattr(subprocess, "run", no_build)
    try:
        wheels = runner_code.process_wheels()
    finally:
        runner_code.process_wheels.cache_clear()

    assert sorted(w.filename for w in wheels) == sorted(
        [WHEEL, "ge_cloud_run_identity-0.1.0-py3-none-any.whl"]
    )
    assert {w.digest for w in wheels} == {
        "sha256:" + hashlib.sha256(b"core").hexdigest(),
        "sha256:" + hashlib.sha256(b"id").hexdigest(),
    }


def test_wheels_added_to_an_image_are_listed_and_turn_team_runs_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paired control-plane adds the team package to its runtime's wheels."""
    from ge_core import runner_code

    wheels = _prebuilt(tmp_path, monkeypatch, **{WHEEL: b"core"})
    team = tmp_path / "team"
    team.mkdir()
    (team / "team_harness-1.0.0-py3-none-any.whl").write_bytes(b"team")
    try:
        assert not runner_code.release_runs_teams()
        runner_code.add_wheels(team, wheels)
        runner_code.process_wheels.cache_clear()
        listed = {w.filename: w.digest for w in runner_code.process_wheels()}
        assert runner_code.release_runs_teams()
        # A wheel of the same name takes the listed one's place.
        (team / "team_harness-1.0.0-py3-none-any.whl").write_bytes(b"newer")
        runner_code.add_wheels(team, wheels)
        relisted = [
            (w.filename, w.path.read_bytes()) for w in runner_code.read_manifest(wheels)
        ]
    finally:
        runner_code.process_wheels.cache_clear()

    assert relisted == [
        (WHEEL, b"core"),
        ("team_harness-1.0.0-py3-none-any.whl", b"newer"),
    ]
    assert listed == {
        WHEEL: "sha256:" + hashlib.sha256(b"core").hexdigest(),
        "team_harness-1.0.0-py3-none-any.whl": "sha256:"
        + hashlib.sha256(b"team").hexdigest(),
    }


def test_adding_no_wheels_leaves_the_manifest_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpaired build's team folder is empty, so its image keeps the same list."""
    from ge_core import runner_code

    wheels = _prebuilt(tmp_path, monkeypatch, **{WHEEL: b"core"})
    before = (wheels / runner_code.MANIFEST_NAME).read_bytes()
    empty = tmp_path / "team"
    empty.mkdir()

    runner_code.add_wheels(empty, wheels)
    runner_code.process_wheels.cache_clear()

    assert (wheels / runner_code.MANIFEST_NAME).read_bytes() == before
    assert sorted(p.name for p in wheels.iterdir()) == sorted([WHEEL, "manifest.json"])


def test_a_prebuilt_wheel_whose_bytes_changed_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core import runner_code

    wheels = _prebuilt(tmp_path, monkeypatch, **{WHEEL: b"core"})
    (wheels / WHEEL).write_bytes(b"tampered")
    try:
        with pytest.raises(runner_code.CodeBundleUnavailable, match=WHEEL):
            runner_code.process_wheels()
        with pytest.raises(runner_code.CodeBundleUnavailable, match=WHEEL):
            runner_code.add_wheels(tmp_path / "no-team", wheels)
    finally:
        runner_code.process_wheels.cache_clear()


def test_a_missing_prebuilt_directory_names_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core import runner_code
    from ge_core.config import get_settings

    monkeypatch.setenv("GE_RUNNER__CODE_WHEELS_DIR", str(tmp_path / "absent"))
    get_settings.cache_clear()
    runner_code.process_wheels.cache_clear()
    try:
        with pytest.raises(
            runner_code.CodeBundleUnavailable, match="GE_RUNNER__CODE_WHEELS_DIR"
        ):
            runner_code.process_wheels()
    finally:
        runner_code.process_wheels.cache_clear()


@pytest.mark.parametrize(
    "manifest",
    ['{"wheels": {"a": 1}}', '{"wheels": [{"filename": "a.whl"}]}', '{"wheels": [3]}'],
    ids=["not-a-list", "row-without-digest", "row-not-an-object"],
)
def test_a_malformed_manifest_is_unavailable_code_not_a_crash(
    tmp_path: Path, manifest: str
) -> None:
    """The worker logs unavailable code and keeps starting; any other error stops it."""
    from ge_core import runner_code

    (tmp_path / runner_code.MANIFEST_NAME).write_text(manifest)

    with pytest.raises(runner_code.CodeBundleUnavailable, match="manifest"):
        runner_code.read_manifest(tmp_path)


def _dependency_wheel(body: bytes) -> bytes:
    """One valid wheel whose package/version remain fixed when its bytes change."""
    import io

    files = {
        "demo_dep/__init__.py": body,
        "demo_dep-1.0.dist-info/METADATA": (
            b"Metadata-Version: 2.1\nName: demo-dep\nVersion: 1.0\n"
        ),
        "demo_dep-1.0.dist-info/WHEEL": (
            b"Wheel-Version: 1.0\n"
            b"Generator: ge-test\n"
            b"Root-Is-Purelib: true\n"
            b"Tag: py3-none-any\n"
        ),
    }
    files["demo_dep-1.0.dist-info/RECORD"] = "".join(
        f"{name},,\n" for name in [*files, "demo_dep-1.0.dist-info/RECORD"]
    ).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as wheel:
        for name, payload in files.items():
            wheel.writestr(name, payload)
    return buffer.getvalue()


def _dependency_sdist(marker: Path) -> bytes:
    """A source build would execute its backend and leave an observable marker."""
    import io
    import tarfile

    files = {
        "pyproject.toml": (
            b"[build-system]\n"
            b"requires=[]\n"
            b'build-backend="backend"\n'
            b'backend-path=["."]\n'
        ),
        "backend.py": (
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
            "raise RuntimeError('source backend executed')\n"
        ).encode(),
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, payload in files.items():
            info = tarfile.TarInfo("demo-dep-1.0/" + name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _locked_dependency_project(root: Path, wheel: bytes, sdist: bytes = b"") -> None:
    """A frozen UV project authorizes known artifacts without contacting a registry."""
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname="ge-core"\nversion="0.1.0"\nrequires-python=">=3.13"\n'
        'dependencies=["demo-dep==1.0"]\n'
    )
    digest = hashlib.sha256(wheel).hexdigest()
    source = (
        'sdist = { url = "https://registry.invalid/demo-dep-1.0.tar.gz", '
        f'hash = "sha256:{hashlib.sha256(sdist).hexdigest()}" }}\n'
        if sdist
        else ""
    )
    (root / "uv.lock").write_text(
        'version=1\nrevision=3\nrequires-python=">=3.13"\n\n'
        '[[package]]\nname="demo-dep"\nversion="1.0"\n'
        'source={registry="https://registry.invalid/simple"}\n'
        + source
        + 'wheels=[{url="https://registry.invalid/demo_dep-1.0-py3-none-any.whl", '
        + f'hash="sha256:{digest}"}}]\n\n'
        '[[package]]\nname="ge-core"\nversion="0.1.0"\nsource={virtual="."}\n'
        'dependencies=[{name="demo-dep"}]\n'
        '[package.metadata]\nrequires-dist=[{name="demo-dep",specifier="==1.0"}]\n'
    )


@pytest.fixture(scope="module")
def _bundled_pip_main(tmp_path_factory: pytest.TempPathFactory):
    """Load CPython's bundled pip CLI entry point once; tests treat it read-only."""
    import ensurepip
    import logging
    import sys

    bundled = next((Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl"))
    pip_dir = tmp_path_factory.mktemp("bundled-pip")
    with zipfile.ZipFile(bundled) as archive:
        archive.extractall(pip_dir)
    prior_modules = set(sys.modules)
    prior_dont_write = sys.dont_write_bytecode
    pip_logger = logging.getLogger("pip")
    prior_handlers = list(pip_logger.handlers)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(pip_dir))
    try:
        from pip._internal.cli.main import main as pip_main

        yield pip_main
    finally:
        sys.dont_write_bytecode = prior_dont_write
        if str(pip_dir) in sys.path:
            sys.path.remove(str(pip_dir))
        pip_logger.handlers[:] = prior_handlers
        for name in list(sys.modules):
            if name not in prior_modules:
                loaded = sys.modules.pop(name, None)
                parent_name, _, attr = name.rpartition(".")
                parent = sys.modules.get(parent_name) if parent_name else None
                if parent is not None and getattr(parent, attr, None) is loaded:
                    delattr(parent, attr)


def _docker_dependency_install(
    pip_main, requirements: Path, index: Path, target: Path
) -> subprocess.CompletedProcess[str]:
    """Run the Dockerfile dependency-install arguments against an offline index."""
    import contextlib
    import io
    import logging
    import shlex
    import warnings

    root = repo_root()
    assert root is not None
    line = next(
        line
        for line in (root / "images/batch-runner/Dockerfile").read_text().splitlines()
        if "pip install " in line and "/stage/requirements.txt" in line
    )
    argv = shlex.split(line.strip().rstrip("; \\"))
    assert argv[0] == "pip"
    argv[0:1] = ["--isolated"]
    argv[argv.index("/stage/requirements.txt")] = str(requirements)
    full_args = [
        *argv,
        "--disable-pip-version-check",
        "--no-index",
        "--find-links",
        str(index),
        "--target",
        str(target),
        "--ignore-installed",
    ]
    stdout, stderr = io.StringIO(), io.StringIO()
    root_logger = logging.getLogger()
    prior_root_handlers = list(root_logger.handlers)
    prior_root_level = root_logger.level
    prior_disable = logging.root.manager.disable
    try:
        with (
            warnings.catch_warnings(),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            returncode = pip_main(full_args)
    finally:
        root_logger.handlers[:] = prior_root_handlers
        root_logger.setLevel(prior_root_level)
        logging.disable(prior_disable)
    return subprocess.CompletedProcess(
        args=["pip", *full_args],
        returncode=returncode,
        stdout=stdout.getvalue(),
        stderr=stderr.getvalue(),
    )


@pytest.mark.parametrize("kind", ["tampered", "unhashed", "sdist"])
def test_image_dependency_install_verifies_locked_artifacts_offline(
    tmp_path: Path, _bundled_pip_main, kind: str
) -> None:
    """Fixed build instructions reject unauthorized bytes and source backends."""
    from ge_core.runner_code import export_requirements

    wheel = _dependency_wheel(b"VALUE = 'locked'\n")
    marker = tmp_path / "backend-ran"
    sdist = _dependency_sdist(marker)
    project = tmp_path / "project"
    _locked_dependency_project(project, wheel, sdist)
    requirements = tmp_path / "requirements.txt"
    exported = export_requirements(project)
    requirements.write_text("demo-dep==1.0\n" if kind == "unhashed" else exported)
    bad_index = tmp_path / "bad-index"
    bad_index.mkdir()
    if kind == "sdist":
        (bad_index / "demo-dep-1.0.tar.gz").write_bytes(sdist)
    else:
        (bad_index / "demo_dep-1.0-py3-none-any.whl").write_bytes(
            _dependency_wheel(b"VALUE = 'tampered'\n") if kind == "tampered" else wheel
        )
    rejected = _docker_dependency_install(
        _bundled_pip_main, requirements, bad_index, tmp_path / "bad"
    )
    assert not marker.exists(), rejected.stdout + rejected.stderr
    assert rejected.returncode != 0, rejected.stdout + rejected.stderr
    reason = {
        "tampered": "do not match the hashes",
        "unhashed": "hashes are required",
        "sdist": "no matching distribution",
    }[kind]
    assert reason in (rejected.stdout + rejected.stderr).lower()
    requirements.write_text(exported)
    good_index = tmp_path / "good-index"
    good_index.mkdir()
    if kind == "sdist":
        (good_index / "demo-dep-1.0.tar.gz").write_bytes(sdist)
    (good_index / "demo_dep-1.0-py3-none-any.whl").write_bytes(wheel)
    accepted = _docker_dependency_install(
        _bundled_pip_main, requirements, good_index, tmp_path / "good"
    )
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert (
        tmp_path / "good/demo_dep/__init__.py"
    ).read_bytes() == b"VALUE = 'locked'\n"
    assert not marker.exists()


def test_image_export_retains_locked_hashes_and_markers_without_workspace_members() -> (
    None
):
    """Image export binds lock artifacts; workspace builds stay editable."""
    import re
    import tomllib

    from ge_core.runner_code import export_requirements, uv_export, workspace_members

    root = repo_root()
    assert root is not None
    original = (root / "uv.lock").read_bytes()
    text = export_requirements(root)
    assert "--hash=sha256:" in text
    assert ";" in text
    assert not re.search(r"^\s*-e ", text, re.MULTILINE)
    assert "git+" not in text
    assert not re.search(r"^harbor(?:-rewardkit)?[= @]", text, re.MULTILINE)
    lock = tomllib.loads(original.decode())
    known = {
        artifact["hash"]
        for package in lock["package"]
        for artifact in [
            *package.get("wheels", []),
            *([package["sdist"]] if "sdist" in package else []),
        ]
    }
    hashes = set(re.findall(r"--hash=(sha256:[a-f0-9]{64})", text))
    assert hashes and hashes <= known
    editable = uv_export(root, "--no-emit-project")
    assert "--hash=" not in editable
    assert "packages/ge-cloud-run-identity" in workspace_members(editable)
    assert (root / "uv.lock").read_bytes() == original


def test_export_requirements_includes_the_hosted_plugin_ge_core_extras() -> None:
    """The image export can request ge-core extras for the plugin-run harness."""
    import re

    from ge_core.runner_code import export_requirements

    root = repo_root()
    assert root is not None
    plain = export_requirements(root)
    assert "deepagents==" not in plain
    assert "claude-agent-sdk==" not in plain
    text = export_requirements(root, extras=("anthropic-usage", "langgraph-runner"))
    for name in (
        "claude-agent-sdk",
        "deepagents",
        "fastmcp",
        "langchain",
        "langchain-anthropic",
        "langchain-openai",
        "langgraph",
    ):
        assert re.search(rf"^{re.escape(name)}==", text, re.MULTILINE), name


def test_requirement_digest_keeps_each_hash_bound_to_its_requirement_and_marker() -> (
    None
):
    """Moving a hash to another marked requirement changes identity."""
    from ge_core.runner_code import requirements_digest

    first = "\n".join(
        [
            'alpha==1 ; sys_platform == "linux" \\',
            " --hash=sha256:aaa",
            'beta==1 ; sys_platform == "win32" \\',
            " --hash=sha256:bbb",
            "",
        ]
    )
    swapped = (
        first.replace("sha256:aaa", "sha256:ccc")
        .replace("sha256:bbb", "sha256:aaa")
        .replace("sha256:ccc", "sha256:bbb")
    )
    assert requirements_digest(first) != requirements_digest(swapped)


def test_requirement_digest_ignores_annotations_and_artifact_order_within_one_pin() -> (
    None
):
    """Only requirement/hash/marker meaning changes the image dependency contract."""
    from ge_core.runner_code import requirements_digest

    first = "\n".join(
        [
            'alpha==1 ; sys_platform == "linux" \\',
            " --hash=sha256:aaa \\",
            " --hash=sha256:bbb",
            "# via other",
            "beta==2",
            "",
        ]
    )
    reordered = "\n".join(
        [
            "beta==2",
            "# generated",
            'alpha==1 ; sys_platform == "linux" \\',
            " --hash=sha256:bbb \\",
            " --hash=sha256:aaa",
            "",
        ]
    )
    assert requirements_digest(first) == requirements_digest(reordered)
