"""Per-job runner code: the wheels a worker ships and the bootstrap that
installs them on the VM before the phase module starts."""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import pytest

from ge_core import runner_bootstrap
from ge_core.adapters.gcs_storage import _key_for as gcs_key
from ge_core.adapters.s3_storage import key_for as s3_key
from ge_core.runner_bootstrap import (
    CODE_STORE_ENV,
    CODE_WHEELS_ENV,
    BootstrapError,
    cas_key,
    install,
    parse_wheels,
)
from ge_core.runner_code import build_wheels
from ge_core.runner_contract import repo_root

DIGEST = "sha256:" + "ab" * 32
WHEEL = "ge_core-0.1.0-py3-none-any.whl"


def test_the_bootstrap_reads_the_key_both_cas_adapters_write() -> None:
    assert cas_key("", DIGEST) == gcs_key(DIGEST)
    assert cas_key("inputs", DIGEST) == f"inputs/{s3_key(DIGEST)}"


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


def test_an_unknown_store_scheme_is_refused() -> None:
    with pytest.raises(BootstrapError, match="unsupported"):
        runner_bootstrap._reader("file:///tmp/cas")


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


def test_the_worker_ships_a_wheel_that_carries_the_runner(tmp_path: Path) -> None:
    """Built from this checkout the way a worker builds it at its first launch."""
    root = repo_root()
    assert root is not None
    wheels = build_wheels(root, tmp_path)

    by_name = {w.filename.split("-", 1)[0]: w for w in wheels}
    core = by_name["ge_core"]
    assert core.digest == "sha256:" + hashlib.sha256(core.path.read_bytes()).hexdigest()
    names = zipfile.ZipFile(core.path).namelist()
    assert "ge_core/gcp_batch/runner.py" in names
    assert "ge_core/aws_batch/runner.py" in names
    assert "ge_cloud_run_identity" in by_name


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
