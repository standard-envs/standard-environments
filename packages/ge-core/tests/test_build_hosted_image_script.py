"""The hosted VM image builder: clean-tree gate, one row per image, pushed digest."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load():
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "build_hosted_image", SCRIPTS / "build_hosted_image.py"
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SCRIPTS))


def test_every_image_row_names_a_dockerfile_in_the_repo() -> None:
    mod = _load()
    assert sorted(mod.IMAGES) == ["control-plane", "web"]
    for image in mod.IMAGES.values():
        assert image.dockerfile.is_file(), image.dockerfile


def test_a_dirty_checkout_is_refused_without_the_flag(monkeypatch) -> None:
    mod = _load()

    def dirty(*, allow_dirty: bool) -> None:
        if not allow_dirty:
            raise mod.DirtyCheckout("refusing to build from a dirty tree")

    monkeypatch.setattr(mod, "_refuse_if_dirty", dirty)
    monkeypatch.setattr(mod.subprocess, "call", lambda *_a, **_k: pytest.fail("built"))

    with pytest.raises(SystemExit, match="dirty tree"):
        mod.main(["web"])


def test_a_push_prints_the_digest_reference_buildx_reported(
    monkeypatch, capsys
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    staged: list[Path] = []
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, staged.append),
    )

    def build(command: list[str]) -> int:
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": "sha256:" + "a" * 64}))
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)

    assert (
        mod.main(["web", "--registry", "r.example/p/ge", "--image-version", "v1"]) == 0
    )

    assert len(staged) == 1
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"pushed r.example/p/ge/web@sha256:{'a' * 64}"
    )


def test_the_control_plane_requirements_leave_out_workspace_and_harbor(
    monkeypatch,
) -> None:
    mod = _load()
    seen: list[list[str]] = []

    def run(command, **_kwargs):
        seen.append(command)

        class Done:
            stdout = ""

        return Done()

    monkeypatch.setattr(mod.subprocess, "run", run)
    mod.control_plane_export("--no-emit-workspace")

    command = seen[0]
    assert command[:2] == ["uv", "export"]
    packages = [command[i + 1] for i, arg in enumerate(command) if arg == "--package"]
    assert packages == ["ge-api", "ge-worker", "ge-orchestrator"]
    assert "--frozen" in command and "--no-emit-workspace" in command


def test_runner_code_is_staged_with_a_manifest_the_worker_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core import runner_code

    script = _load()

    def fake_build(root: Path, out_dir: Path) -> tuple[runner_code.CodeWheel, ...]:
        assert root == script.REPO_ROOT
        body = b"ge-core wheel"
        path = out_dir / "ge_core-0.1.0-py3-none-any.whl"
        path.write_bytes(body)
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        return (runner_code.CodeWheel(path.name, digest, path),)

    monkeypatch.setattr(script, "build_wheels", fake_build)

    script._stage_runner_code(tmp_path)

    staged = runner_code.read_manifest(tmp_path / "runner-code")
    assert [w.filename for w in staged] == ["ge_core-0.1.0-py3-none-any.whl"]


def test_the_control_plane_image_points_the_worker_at_its_runner_code() -> None:
    dockerfile = (
        SCRIPTS.parent / "images" / "control-plane" / "Dockerfile"
    ).read_text()

    assert "COPY runner-code /opt/ge/runner-code" in dockerfile
    assert "GE_RUNNER__CODE_WHEELS_DIR=/opt/ge/runner-code" in dockerfile
