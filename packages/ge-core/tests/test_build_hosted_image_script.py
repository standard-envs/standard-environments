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
    assert sorted(mod.IMAGES) == ["control-plane", "db-dump", "web"]
    for image in mod.IMAGES.values():
        assert image.dockerfile.is_file(), image.dockerfile


def test_the_db_dump_image_carries_its_script_and_a_matching_client(tmp_path) -> None:
    mod = _load()
    mod.IMAGES["db-dump"].stage(tmp_path)
    assert (tmp_path / "infra" / "db-dumps" / "dump.sh").is_file()
    dockerfile = mod.IMAGES["db-dump"].dockerfile.read_text()
    assert "POSTGRESQL_CLIENT_VERSION=18." in dockerfile
    assert (
        "docker.io" not in dockerfile and "FROM us-east1-docker.pkg.dev/" in dockerfile
    )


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
    from ge_core.runner_contract import runner_contract_digest

    metadata = json.loads(
        (tmp_path / "runner-code" / "runner-contract.json").read_text()
    )
    assert metadata["contract"] == runner_contract_digest()
    assert len(metadata["source_commit"]) == 40


def test_the_control_plane_image_points_the_worker_at_its_runner_code() -> None:
    dockerfile = (
        SCRIPTS.parent / "images" / "control-plane" / "Dockerfile"
    ).read_text()

    assert "COPY runner-code /opt/ge/runner-code" in dockerfile
    assert "GE_RUNNER__CODE_WHEELS_DIR=/opt/ge/runner-code" in dockerfile
    assert "GE_RUNNER_METADATA=/opt/ge/runner-code/runner-contract.json" in dockerfile


def test_hosted_build_refuses_an_unknown_runner_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed lock export must stop the build before invalid metadata is staged."""
    script = _load()
    monkeypatch.setattr(script, "build_wheels", lambda _root, _out: ())
    monkeypatch.setattr(script, "runner_contract_digest", lambda: None)

    with pytest.raises(ValueError, match="runner contract is unavailable"):
        script._stage_runner_code(tmp_path)
    assert not (tmp_path / "runner-code" / "runner-contract.json").exists()


def test_json_ends_with_the_pushed_reference_the_deploy_payload_reads(
    monkeypatch, capsys
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )

    def build(command: list[str]) -> int:
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": "sha256:" + "b" * 64}))
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)

    status = mod.main(
        ["web", "--registry", "r.example/p/ge", "--image-version", "sha-abc", "--json"]
    )

    assert status == 0
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["image"] == "web"
    assert record["tag"] == "r.example/p/ge/web:sha-abc"
    assert record["ref"] == f"r.example/p/ge/web@sha256:{'b' * 64}"
    assert len(record["commit"]) == 40


def test_json_is_never_printed_when_buildx_reports_no_digest(
    monkeypatch, capsys
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    monkeypatch.setattr(mod.subprocess, "call", lambda _command: 0)

    with pytest.raises(SystemExit, match="reported no digest"):
        mod.main(["web", "--json"])
    assert "{" not in capsys.readouterr().out


def _registry(monkeypatch, mod, manifests: dict[str, str]) -> list[list[str]]:
    """`docker buildx imagetools inspect` over pushed tags, as probed on 2026-09-28:
    the index JSON with its digest, or exit 1 and "not found"."""
    inspected: list[list[str]] = []
    real_run = mod.subprocess.run

    def run(command, *args, **kwargs):
        if command[:4] != ["docker", "buildx", "imagetools", "inspect"]:
            return real_run(command, *args, **kwargs)
        inspected.append(command)
        digest = manifests.get(command[4])
        if digest is None:
            return mod.subprocess.CompletedProcess(
                command, 1, "", f"ERROR: {command[4]}: not found\n"
            )
        index = {"schemaVersion": 2, "digest": digest, "manifests": []}
        return mod.subprocess.CompletedProcess(command, 0, json.dumps(index), "")

    monkeypatch.setattr(mod.subprocess, "run", run)
    return inspected


def test_reuse_names_the_digest_already_pushed_for_the_tag_without_building(
    monkeypatch, capsys
) -> None:
    """A release promotes the images CI built on merge, not a rebuild of them."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod.subprocess, "call", lambda *_a, **_k: pytest.fail("built"))
    tag = "r.example/p/ge/web:sha-abc"
    inspected = _registry(monkeypatch, mod, {tag: "sha256:" + "c" * 64})

    status = mod.main(
        ["web", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
        + ["--json", "--reuse"]
    )

    assert status == 0
    assert inspected[0][4] == tag
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["ref"] == f"r.example/p/ge/web@sha256:{'c' * 64}"
    assert record["tag"] == tag


def test_reuse_builds_when_the_tag_was_never_pushed(monkeypatch, capsys) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setitem(
        mod.IMAGES,
        "web",
        mod.HostedImage("web", mod.IMAGES["web"].dockerfile, lambda _context: None),
    )
    _registry(monkeypatch, mod, {})

    def build(command: list[str]) -> int:
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": "sha256:" + "d" * 64}))
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)

    status = mod.main(
        ["web", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
        + ["--json", "--reuse"]
    )

    assert status == 0
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["ref"] == f"r.example/p/ge/web@sha256:{'d' * 64}"


def test_reuse_stops_when_the_registry_fails_for_another_reason(monkeypatch) -> None:
    """PR 527 review: an expired credential or a network error is not a missing tag;
    rebuilding would overwrite the digest the merge pushed."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod.subprocess, "call", lambda *_a, **_k: pytest.fail("built"))
    real_run = mod.subprocess.run

    def run(command, *args, **kwargs):
        if command[:4] != ["docker", "buildx", "imagetools", "inspect"]:
            return real_run(command, *args, **kwargs)
        return mod.subprocess.CompletedProcess(
            command, 1, "", "ERROR: failed to authorize: 401 Unauthorized\n"
        )

    monkeypatch.setattr(mod.subprocess, "run", run)

    with pytest.raises(SystemExit, match="401 Unauthorized"):
        mod.main(
            ["web", "--registry", "r.example/p/ge", "--image-version", "sha-abc"]
            + ["--reuse"]
        )


def test_the_image_ships_the_gateway_smoke_ledger_where_settings_find_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ge_core import config

    script = _load()

    script._stage_app(tmp_path)

    app = tmp_path / "app"
    monkeypatch.chdir(app)
    monkeypatch.setattr(
        config, "__file__", str(tmp_path / "a" / "b" / "c" / "d" / "e.py")
    )
    assert config._default_smoke_proof_seed() == (
        app / "okf" / "research" / "gateway-smokes.json"
    )


def test_the_control_plane_image_bakes_and_checks_every_listing_clis_newest_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest releases resolve at build into `baked_clis.toml`, which the CLI layer
    installs and version-checks above the wheel block, naming no CLI itself."""
    from ge_core.pinned_clis import PINNED_CLIS

    script = _load()
    monkeypatch.setattr(script, "_baked_clis_toml", lambda: "# resolved rows\n")

    script._stage_clis(tmp_path)

    staged = tmp_path / "clis" / "packages" / "ge-core" / "src" / "ge_core"
    assert (staged / "pinned_clis.py").is_file()
    assert (staged / "pinned_clis.toml").is_file()  # read at import for the run fields
    assert (tmp_path / "clis" / "baked_clis.toml").read_text() == "# resolved rows\n"
    dockerfile = (
        SCRIPTS.parent / "images" / "control-plane" / "Dockerfile"
    ).read_text()
    block = dockerfile[dockerfile.index("COPY clis/") : dockerfile.index("COPY stage")]
    assert "clis/baked_clis.toml" in block
    rows = "--rows /opt/ge/clis/baked_clis.toml"
    assert f"pinned_clis.py {rows} install" in block
    assert f"pinned_clis.py {rows} check" in block and "--home-base" in block
    assert "/stage" not in block
    assert not [row.name for row in PINNED_CLIS if row.name in block]


def test_the_build_resolves_baked_rows_from_the_registries(tmp_path: Path) -> None:
    """L6 review #5: the real resolution, over the recorded npm and GitHub answers."""
    import asyncio
    import tomllib

    import httpx

    fixtures = Path(__file__).parent / "fixtures"
    codex = json.loads((fixtures / "npm" / "codex-packument.json").read_text())
    agy = json.loads(
        (fixtures / "cli_listing" / "agy-github-releases.json").read_text()
    )

    def registries(request: httpx.Request) -> httpx.Response:
        """npm's codex packument and GitHub's agy releases, one page."""
        if request.url.path == "/@openai/codex":
            return httpx.Response(200, json=codex)
        page = request.url.params.get("page")
        return httpx.Response(200, json=agy if page == "1" else [])

    script = _load()
    text = asyncio.run(script._resolve_baked_clis(httpx.MockTransport(registries)))

    rows = {row["name"]: row["version"] for row in tomllib.loads(text)["cli"]}
    assert rows == {"codex": "0.156.1", "agy": "1.2.14"}


def test_the_control_plane_image_keeps_the_harbor_wheel_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging writes the manifest into `/stage`; the image keeps it before cleanup."""
    from ge_core.harbor import pin

    script = _load()
    staged: list[Path] = []
    monkeypatch.setattr(script, "harbor_fork_pin", lambda: None)
    monkeypatch.setattr(
        script, "stage_harbor_wheels", lambda _pin, out: staged.append(out)
    )
    monkeypatch.setattr(script, "workspace_members", lambda _export: [])
    monkeypatch.setattr(script, "control_plane_export", lambda *_extra: "")
    monkeypatch.setattr(script, "_stage_runner_code", lambda _context: None)
    # The CLI rows resolve from npm and GitHub; their own tests cover that call
    monkeypatch.setattr(script, "_stage_clis", lambda _context: None)

    script._stage_control_plane(tmp_path)

    assert staged == [tmp_path / "stage"]
    dockerfile = (
        SCRIPTS.parent / "images" / "control-plane" / "Dockerfile"
    ).read_text()
    keep = "install -D -m 0644 /stage/harbor-wheels.json /opt/ge/harbor-wheels.json"
    assert keep in dockerfile
    assert dockerfile.index(keep) < dockerfile.index("rm -rf /stage")
    assert str(pin.WHEEL_MANIFEST_PATH) == "/opt/ge/harbor-wheels.json"


def test_the_control_plane_user_has_a_passwd_entry_and_home() -> None:
    """OpenSSH refuses a uid with no passwd entry ("No user exists for uid 65532") and
    Harbor cannot expand `~`, so the EC2 canary dac7b07c failed after its trial ran."""
    dockerfile = (
        SCRIPTS.parent / "images" / "control-plane" / "Dockerfile"
    ).read_text()
    created = dockerfile.find("useradd --uid 65532")
    switched = dockerfile.rfind("USER 65532:65532")

    assert created != -1 and created < switched
    assert "--home-dir /home/ge" in dockerfile and "--create-home" in dockerfile
