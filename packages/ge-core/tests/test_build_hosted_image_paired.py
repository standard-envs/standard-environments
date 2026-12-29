"""Paired public + private candidate image tests for scripts/build_hosted_image.py."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from hosted_image_test_support import (
    _git,
    _load,
)
from hosted_image_test_support import (
    _no_host_images as _no_host_images,
)


def _write_wheel(dest: Path, package: str, files: dict[str, str]) -> Path:
    """Write a minimal PEP 427 wheel with a valid RECORD file."""
    dist_info = f"{package}-0.1.0.dist-info"
    wheel_path = dest / f"{package}-0.1.0-py3-none-any.whl"
    entries = {
        **files,
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {package}\nVersion: 0.1.0\n"
        ),
    }
    record_rows: list[tuple[str, str, str]] = []
    with zipfile.ZipFile(wheel_path, "w") as archive:
        for name, text in sorted(entries.items()):
            data = text.encode("utf-8")
            archive.writestr(
                zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0)), data
            )
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            record_rows.append((name, f"sha256={digest}", str(len(data))))
        record_name = f"{dist_info}/RECORD"
        record_rows.append((record_name, "", ""))
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows(record_rows)
        archive.writestr(
            zipfile.ZipInfo(record_name, date_time=(1980, 1, 1, 0, 0, 0)),
            buf.getvalue().encode("utf-8"),
        )
    return wheel_path


def _sample_entrypoint_files() -> tuple[dict[str, str], dict[str, str]]:
    """Minimal ge_api and ge_worker files carrying the exact real __main__ tails."""
    api_files = {
        "ge_api/__init__.py": "",
        "ge_api/serve.py": (
            "def main(argv=None, *, app='ge_api.main:app'):\n"
            "    print(f'PUBLIC_SERVE:{app}')\n\n\n"
            "if __name__ == '__main__':\n".replace("'", '"')
            + "    main()\n"
        ),
        "ge_api/cli.py": (
            "def main(argv=None, **kwargs):\n"
            "    print(f'PUBLIC_CLI:{sorted(kwargs.items())}')\n"
            "    return 0\n\n\n"
            'if __name__ == "__main__":  # pragma: no cover\n'
            "    raise SystemExit(main())\n"
        ),
    }
    worker_files = {
        "ge_worker/__init__.py": "",
        "ge_worker/main.py": (
            "def main(**options):\n"
            "    print(f'PUBLIC_WORKER:{sorted(options.items())}')\n\n\n"
            'if __name__ == "__main__":\n'
            "    main()\n"
        ),
        "ge_worker/billing_job.py": (
            "def main():\n    print('PUBLIC_BILLING')\n\n\n"
            'if __name__ == "__main__":\n'
            "    main()\n"
        ),
    }
    return api_files, worker_files


def _write_fake_hosted_pkg(root: Path) -> None:
    """Create a minimal ge_hosted package mimicking real callbacks into core."""
    pkg = root / "ge_hosted"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "serve.py").write_text(
        "from ge_api import serve as public_serve\n"
        "def main():\n"
        "    print('HOSTED_SERVE')\n"
        "    public_serve.main(app='ge_hosted.api:app')\n",
        encoding="utf-8",
    )
    (pkg / "cli.py").write_text(
        "from ge_api import cli as public_cli\n"
        "def main(argv=None):\n"
        "    print('HOSTED_CLI')\n"
        "    return public_cli.main(argv, hosted=True)\n",
        encoding="utf-8",
    )
    (pkg / "worker.py").write_text(
        "from ge_worker import main as worker_main\n"
        "def main():\n"
        "    print('HOSTED_WORKER')\n"
        "    worker_main.main(hosted=True)\n",
        encoding="utf-8",
    )
    (pkg / "billing_job.py").write_text(
        "def main():\n    print('HOSTED_BILLING')\n",
        encoding="utf-8",
    )


def test_patch_hosted_wheels_delegates_all_four_entrypoints_without_recursion(
    tmp_path: Path,
) -> None:
    """Patched wheels rewrite RECORD cleanly, delegate all 4 __main__ blocks without
    recursion, and crash loudly instead of falling back when ge_hosted is missing."""
    mod = _load()
    stage = tmp_path / "stage"
    stage.mkdir()
    api_files, worker_files = _sample_entrypoint_files()
    api_whl = _write_wheel(stage, "ge_api", api_files)
    worker_whl = _write_wheel(stage, "ge_worker", worker_files)

    mod._patch_hosted_wheels(stage)

    # Verify RECORD hashes and sizes match every rewritten wheel member.
    site = tmp_path / "site"
    site.mkdir()
    for whl in (api_whl, worker_whl):
        with zipfile.ZipFile(whl) as archive:
            record_name = next(
                n for n in archive.namelist() if n.endswith(".dist-info/RECORD")
            )
            rows = list(csv.reader(archive.read(record_name).decode().splitlines()))
            by_name = {name: (h, size) for name, h, size in rows}
            for name in archive.namelist():
                if name == record_name:
                    assert by_name[name] == ("", "")
                    continue
                data = archive.read(name)
                expected_hash = "sha256=" + base64.urlsafe_b64encode(
                    hashlib.sha256(data).digest()
                ).rstrip(b"=").decode("ascii")
                assert by_name[name] == (expected_hash, str(len(data)))
            archive.extractall(site)

    # Without ge_hosted, launching any patched entrypoint must fail (no fallback).
    env_missing = {**os.environ, "PYTHONPATH": str(site)}
    missing = subprocess.run(
        [sys.executable, "-m", "ge_api.serve"],
        capture_output=True,
        text=True,
        env=env_missing,
        check=False,
    )
    assert missing.returncode != 0
    assert "PUBLIC_SERVE" not in missing.stdout

    # With ge_hosted present, all 4 entrypoints delegate cleanly with zero recursion.
    _write_fake_hosted_pkg(site)
    env_ok = {**os.environ, "PYTHONPATH": str(site)}
    expected = {
        "ge_api.serve": ["HOSTED_SERVE", "PUBLIC_SERVE:ge_hosted.api:app"],
        "ge_api.cli": ["HOSTED_CLI", "PUBLIC_CLI:[('hosted', True)]"],
        "ge_worker.main": ["HOSTED_WORKER", "PUBLIC_WORKER:[('hosted', True)]"],
        "ge_worker.billing_job": ["HOSTED_BILLING"],
    }
    for module_name, lines in expected.items():
        run = subprocess.run(
            [sys.executable, "-m", module_name],
            capture_output=True,
            text=True,
            env=env_ok,
            check=False,
        )
        assert run.returncode == 0, f"{module_name}: {run.stderr}"
        assert run.stdout.splitlines() == lines


def test_patch_hosted_wheels_fails_loudly_when_tail_drifts(tmp_path: Path) -> None:
    """Staging fails loudly if a public entrypoint's __main__ tail no longer matches."""
    mod = _load()
    stage = tmp_path / "stage"
    stage.mkdir()
    api_files, worker_files = _sample_entrypoint_files()
    api_files["ge_api/serve.py"] = (
        "def main():\n    pass\n\nif __name__ == '__main__':\n    main(custom=True)\n"
    )
    _write_wheel(stage, "ge_api", api_files)
    _write_wheel(stage, "ge_worker", worker_files)

    with pytest.raises(ValueError, match="ge_api/serve.py"):
        mod._patch_hosted_wheels(stage)


def test_real_public_entrypoints_match_hosted_launcher_tails() -> None:
    """Every real public entrypoint matches its exact tail in _HOSTED_LAUNCHERS."""
    mod = _load()
    roots = {
        "ge_api/serve.py": mod.REPO_ROOT / "services/api/src/ge_api/serve.py",
        "ge_api/cli.py": mod.REPO_ROOT / "services/api/src/ge_api/cli.py",
        "ge_worker/main.py": mod.REPO_ROOT / "services/worker/src/ge_worker/main.py",
        "ge_worker/billing_job.py": (
            mod.REPO_ROOT / "services/worker/src/ge_worker/billing_job.py"
        ),
    }
    assert set(roots) == set(mod._HOSTED_LAUNCHERS)
    for member, path in roots.items():
        _prefix, expected_tail, _replacement = mod._HOSTED_LAUNCHERS[member]
        text = path.read_text(encoding="utf-8").rstrip("\n")
        assert text.endswith(expected_tail), member


def test_control_plane_dockerfile_wires_hosted_profile_pth_and_import_check() -> None:
    """control-plane Dockerfile accepts GE_HOSTED_PROFILE, adds /app .pth, and
    verifies hosted imports at build time when GE_HOSTED_PROFILE is non-empty."""
    mod = _load()
    dockerfile = (mod.REPO_ROOT / "images" / "control-plane" / "Dockerfile").read_text()
    assert "ARG GE_HOSTED_PROFILE=" in dockerfile
    assert "ENV GE_HOSTED_PROFILE=${GE_HOSTED_PROFILE}" in dockerfile
    assert "ge_hosted_app.pth" in dockerfile
    for module in (
        "ge_hosted.api",
        "ge_hosted.billing_job",
        "ge_hosted.cli",
        "ge_hosted.serve",
        "ge_hosted.worker",
    ):
        assert module in dockerfile


def _init_hosted_repo(
    hosted_dir: Path,
    *,
    hosted_marker: str = "v1",
    private_heads: tuple[tuple[str, str | None, str | None], ...] = (
        ("bbbb2222bbbb", None, "aaaa1111aaaa"),
    ),
    web_marker: str = "web-v1",
    zero_marker: str = "export const z = 1;\n",
) -> str:
    """Create a minimal private .hosted git repo with stub assemblers."""
    hosted_dir.mkdir(parents=True, exist_ok=True)
    if not (hosted_dir / ".git").exists():
        _git(hosted_dir, "init", "-b", "main")
        _git(hosted_dir, "config", "user.name", "Test")
        _git(hosted_dir, "config", "user.email", "test@example.com")

    (hosted_dir / "ge_hosted").mkdir(exist_ok=True)
    (hosted_dir / "ge_hosted" / "__init__.py").write_text(
        f"MARKER = {hosted_marker!r}\n", encoding="utf-8"
    )
    (hosted_dir / "scripts").mkdir(exist_ok=True)
    (hosted_dir / "scripts" / "__init__.py").write_text("", encoding="utf-8")
    (hosted_dir / "scripts" / "core_checkout.py").write_text(
        "OK = True\n", encoding="utf-8"
    )

    # Stub assemble_migrations.py matching RS-06's exact CLI signature.
    revs_literal = repr(list(private_heads))
    (hosted_dir / "scripts" / "assemble_migrations.py").write_text(
        "import argparse, json\n"
        "from pathlib import Path\n"
        "from scripts import core_checkout\n"
        "assert core_checkout.OK\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('app', type=Path)\n"
        "p.add_argument('--repo-root', type=Path)\n"
        "p.add_argument('--core-dir', type=Path)\n"
        "p.add_argument('--core-sha')\n"
        "p.add_argument('--private-commit')\n"
        "p.add_argument('--live', action='store_true')\n"
        "args = p.parse_args()\n"
        "mig = args.app / 'services' / 'api' / 'migrations'\n"
        "vers = mig / 'versions'\n"
        "vers.mkdir(parents=True, exist_ok=True)\n"
        "(mig / 'env.py').write_text('# env\\n')\n"
        "(vers / '0001_core.py').write_text(\n"
        "    'revision = \"aaaa1111aaaa\"\\ndown_revision = None\\n'\n"
        ")\n"
        f"for idx, (rev, down, dep) in enumerate({revs_literal}, start=2):\n"
        "    body = f'revision = {rev!r}\\ndown_revision = {down!r}\\n'\n"
        "    if dep is not None:\n"
        "        body += f'depends_on = {dep!r}\\n'\n"
        "    body += f'branch_labels = (\"hosted_{idx}\",)\\n'\n"
        "    (vers / f'{idx:04d}_{rev}.py').write_text(body)\n"
        f"consumed = {{x for _r, d, dep in {revs_literal} for x in (d, dep) if x}}\n"
        f"eff = sorted(r for r in ('aaaa1111aaaa', *(r for r, _, _ in {revs_literal})) "
        "if r not in consumed)\n"
        "(mig / 'HEAD').write_text(''.join(f'{h}\\n' for h in eff), encoding='utf-8')\n"
        "print(json.dumps({'core_commit': args.core_sha, "
        "'private_commit': args.private_commit}))\n",
        encoding="utf-8",
    )

    (hosted_dir / "hosted_web").mkdir(exist_ok=True)
    (hosted_dir / "hosted_web" / "marker.txt").write_text(web_marker, encoding="utf-8")
    (hosted_dir / "hosted_web" / "zero_schema.ts").write_text(
        zero_marker, encoding="utf-8"
    )
    # Stub assemble_web_zero.py matching RS-05's exact CLI signature.
    (hosted_dir / "scripts" / "assemble_web_zero.py").write_text(
        "import argparse, json, subprocess\n"
        "from pathlib import Path\n"
        "from scripts import core_checkout\n"
        "assert core_checkout.OK\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('dest', type=Path)\n"
        "p.add_argument('--profile')\n"
        "p.add_argument('--public', action='store_true')\n"
        "p.add_argument('--core-dir', type=Path)\n"
        "p.add_argument('--core-sha')\n"
        "p.add_argument('--private-commit')\n"
        "p.add_argument('--live', action='store_true')\n"
        "args = p.parse_args()\n"
        "root = Path(__file__).resolve().parents[1]\n"
        "ref = args.private_commit or 'HEAD'\n"
        "web_text = subprocess.run(\n"
        "    ['git', '-C', str(root), 'show', f'{ref}:hosted_web/marker.txt'],\n"
        "    check=True, capture_output=True, text=True,\n"
        ").stdout\n"
        "zero_text = subprocess.run(\n"
        "    ['git', '-C', str(root), 'show', f'{ref}:hosted_web/zero_schema.ts'],\n"
        "    check=True, capture_output=True, text=True,\n"
        ").stdout\n"
        "(args.dest / 'web').mkdir(parents=True, exist_ok=True)\n"
        "(args.dest / 'web' / 'hosted.txt').write_text(\n"
        "    web_text + (args.profile or '')\n"
        ")\n"
        "(args.dest / 'services' / 'zero' / 'src').mkdir(parents=True, exist_ok=True)\n"
        "(args.dest / 'services' / 'zero' / 'package.json').write_text(\n"
        '    \'{"name": "zero"}\\n\'\n'
        ")\n"
        "(args.dest / 'services' / 'zero' / 'package-lock.json').write_text('{}\\n')\n"
        "(args.dest / 'services' / 'zero' / 'src' / 'schema.ts').write_text(\n"
        "    zero_text\n"
        ")\n"
        "print(json.dumps({'profile': args.profile}))\n",
        encoding="utf-8",
    )
    # Stub stage_team_harness.py: one wheel holding the commits it was asked for.
    (hosted_dir / "scripts" / "stage_team_harness.py").write_text(
        "import argparse\n"
        "from pathlib import Path\n"
        "from scripts import core_checkout\n"
        "assert core_checkout.OK\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('folder', type=Path)\n"
        "p.add_argument('--core-dir', type=Path, required=True)\n"
        "p.add_argument('--core-sha', required=True)\n"
        "source = p.add_mutually_exclusive_group(required=True)\n"
        "source.add_argument('--private-commit')\n"
        "source.add_argument('--live', action='store_true')\n"
        "args = p.parse_args()\n"
        "assert (args.core_dir / 'packages' / 'ge-core').is_dir()\n"
        "(args.folder / 'team_harness-1.0.0-py3-none-any.whl').write_text(\n"
        "    f'{args.core_sha} {args.private_commit} {args.live}'\n"
        ")\n",
        encoding="utf-8",
    )
    _git(hosted_dir, "add", ".")
    _git(hosted_dir, "commit", "-m", f"hosted {hosted_marker} {web_marker}")
    return _git(hosted_dir, "rev-parse", "HEAD").strip()


def _stub_control_plane_build(
    monkeypatch: pytest.MonkeyPatch,
    mod: Any,
    *,
    built_commands: list[list[str]],
    digest: str = "sha256:" + "d" * 64,
    registry: dict[str, str] | None = None,
) -> None:
    """Stub docker/uv calls for fast control-plane main() tests."""
    api_files, worker_files = _sample_entrypoint_files()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod, "_baked_clis_toml", lambda: "# baked\n")
    monkeypatch.setattr(mod, "_runner_contract", lambda: "c" * 64)
    monkeypatch.setattr(
        mod,
        "workspace_members",
        lambda _export: ["services/api", "services/worker"],
    )
    monkeypatch.setattr(mod, "execution_members", lambda _root: ())
    monkeypatch.setattr(mod, "control_plane_export", lambda *_extra: "")
    monkeypatch.setattr(mod, "drop_older_local_copies", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "add_tag", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "local_image_id", lambda *_a: None)
    monkeypatch.setattr(mod, "trusted_runner_source", lambda *_a: True)

    reg = registry or {}
    monkeypatch.setattr(
        mod,
        "pushed_reference",
        lambda tag: f"{tag.rsplit(':', 1)[0]}@{reg[tag]}" if tag in reg else None,
    )

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["uv", "build", "--quiet"]:
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
            cwd = Path(kwargs["cwd"])
            if cwd.name == "api":
                _write_wheel(out_dir, "ge_api", api_files)
            elif cwd.name == "worker":
                _write_wheel(out_dir, "ge_worker", worker_files)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    def fake_call(cmd, *_args, **_kwargs):
        actual = list(cmd)
        if actual and actual[0].endswith("retry_network.sh"):
            actual = actual[2:]
        built_commands.append(actual)
        if "--metadata-file" in actual:
            meta = Path(actual[actual.index("--metadata-file") + 1])
            meta.write_text(json.dumps({"containerimage.digest": digest}))
        return 0

    monkeypatch.setattr(mod.subprocess, "call", fake_call)


def test_paired_control_plane_emits_alembic_head_and_changes_tag_on_hosted_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Paired control-plane emits top-level alembic_head and hosted provenance, passes
    GE_HOSTED_PROFILE, changes content tag on H-only edits, and leaves public-only
    records unchanged."""
    mod = _load()
    base_ref = f"r.example/p/ge/runtime@sha256:{'1' * 64}"
    hosted_dir = tmp_path / ".hosted"
    sha1 = _init_hosted_repo(
        hosted_dir,
        hosted_marker="v1",
        private_heads=(
            ("bbbb2222bbbb", None, "aaaa1111aaaa"),
            ("cccc3333cccc", None, None),
        ),
    )

    # 1. Public-only control-plane build keeps today's JSON shape (no alembic_head).
    pub_cmds: list[list[str]] = []
    _stub_control_plane_build(monkeypatch, mod, built_commands=pub_cmds)
    rc_pub = mod.main(
        [
            "control-plane",
            "--registry",
            "r.example/p/ge",
            "--base-ref",
            base_ref,
            "--json",
        ]
    )
    assert rc_pub == 0
    pub_row = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert "alembic_head" not in pub_row
    assert "private_commit" not in pub_row
    assert "hosted_profile" not in pub_row
    assert not any(arg.startswith("GE_HOSTED_PROFILE=") for arg in pub_cmds[0])

    # 2. Paired control-plane emits sorted effective heads (depends_on collapses core).
    pair_cmds: list[list[str]] = []
    _stub_control_plane_build(monkeypatch, mod, built_commands=pair_cmds)
    rc1 = mod.main(
        [
            "control-plane",
            "--registry",
            "r.example/p/ge",
            "--base-ref",
            base_ref,
            "--hosted-dir",
            str(hosted_dir),
            "--hosted-sha",
            sha1,
            "--hosted-profile",
            "production",
            "--json",
        ]
    )
    assert rc1 == 0
    row1 = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert row1["alembic_head"] == "bbbb2222bbbb,cccc3333cccc"
    assert row1["private_commit"] == sha1
    assert row1["hosted_profile"] == "production"
    assert "GE_HOSTED_PROFILE=production" in pair_cmds[0]

    # 3. An H-only edit changes the paired control-plane content tag.
    sha2 = _init_hosted_repo(
        hosted_dir,
        hosted_marker="v2",
        private_heads=(("bbbb2222bbbb", None, "aaaa1111aaaa"),),
    )
    pair_cmds2: list[list[str]] = []
    _stub_control_plane_build(monkeypatch, mod, built_commands=pair_cmds2)
    rc2 = mod.main(
        [
            "control-plane",
            "--registry",
            "r.example/p/ge",
            "--base-ref",
            base_ref,
            "--hosted-dir",
            str(hosted_dir),
            "--hosted-sha",
            sha2,
            "--hosted-profile",
            "production",
            "--json",
        ]
    )
    assert rc2 == 0
    row2 = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert row2["alembic_head"] == "bbbb2222bbbb"
    assert row2["tag"] != row1["tag"]


@pytest.mark.parametrize("dirty", [False, True], ids=["clean", "dirty"])
def test_a_paired_control_plane_stages_the_team_harness_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dirty: bool
) -> None:
    """The private checkout is asked for the exact pair, or for its working tree when
    the build is a dirty one."""
    mod = _load()
    _stub_control_plane_build(monkeypatch, mod, built_commands=[])
    sha = _init_hosted_repo(tmp_path / ".hosted")
    pair = mod.HostedPair(tmp_path / ".hosted", sha, "production", allow_dirty=dirty)
    core_sha = _git(mod.REPO_ROOT, "rev-parse", "HEAD").strip()
    context = tmp_path / "context"
    context.mkdir()

    mod._stage_control_plane(context, source_commit=core_sha, hosted=pair)

    (wheel,) = (context / "team").iterdir()
    assert wheel.name == "team_harness-1.0.0-py3-none-any.whl"
    asked = "None True" if dirty else f"{sha} False"
    assert wheel.read_text() == f"{core_sha} {asked}"


@pytest.fixture(scope="module")
def paired_app_builder() -> Any:
    """Load the builder once for the paired app staging tests."""
    return _load()


def _init_bake_hosted(hosted: Path) -> None:
    """Create the hosted paths needed by bake-script staging."""
    hosted.mkdir()
    _git(hosted, "init", "-q")
    (hosted / "ge_hosted").mkdir()
    (hosted / "ge_hosted/__init__.py").write_text("")
    (hosted / "scripts").mkdir()


def test_paired_app_stages_bake_controller_from_selected_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paired_app_builder: Any
) -> None:
    """Bake scripts come from the selected pair without the private guest recipe."""
    mod = paired_app_builder
    monkeypatch.setattr(mod, "_archive", lambda *_args: None)
    monkeypatch.setattr(mod, "_run_hosted_script", lambda *_args: None)
    monkeypatch.setattr(mod, "plugin_paths", lambda: ())
    hosted = tmp_path / "hosted"
    _init_bake_hosted(hosted)
    names = ("bake_sandbox_base.py", "sandbox_bake_inputs.py", "sandbox_bake_job.py")
    for name in names:
        (hosted / "scripts" / name).write_text(f"selected {name}\n")
    (hosted / "sandbox_image").mkdir()
    (hosted / "sandbox_image" / "install.sh").write_text("private recipe\n")
    _git(hosted, "add", "ge_hosted", "scripts", "sandbox_image")
    _git(hosted, "commit", "-qm", "controller")
    selected = _git(hosted, "rev-parse", "HEAD").strip()
    for name in names:
        (hosted / "scripts" / name).write_text("unselected edit\n")
    context = tmp_path / "context"
    context.mkdir()

    mod._stage_app(context, hosted=mod.HostedPair(hosted, selected, "production"))

    for name in names:
        staged = context / "app" / "scripts" / name
        assert staged.is_file()
        assert staged.read_text() == f"selected {name}\n"
    assert not (context / "app" / "sandbox_image" / "install.sh").exists()


def test_paired_app_supports_older_and_dirty_hosted_checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paired_app_builder: Any
) -> None:
    """Old pairs stage available scripts; dirty pairs use working-tree contents."""
    mod = paired_app_builder
    monkeypatch.setattr(mod, "_archive", lambda *_args: None)
    monkeypatch.setattr(mod, "_run_hosted_script", lambda *_args: None)
    monkeypatch.setattr(mod, "plugin_paths", lambda: ())
    hosted = tmp_path / "hosted"
    _init_bake_hosted(hosted)
    baker = hosted / "scripts" / "bake_sandbox_base.py"
    baker.write_text("old baker\n")
    _git(hosted, "add", "ge_hosted", "scripts/bake_sandbox_base.py")
    _git(hosted, "commit", "-qm", "old baker")
    old = _git(hosted, "rev-parse", "HEAD").strip()
    baker.write_text("dirty baker\n")
    (hosted / "scripts" / "sandbox_bake_job.py").write_text("dirty job\n")

    for label, dirty in (("old", False), ("dirty", True)):
        context = tmp_path / label
        context.mkdir()
        mod._stage_app(
            context, hosted=mod.HostedPair(hosted, old, "production", allow_dirty=dirty)
        )
    assert (
        tmp_path / "old/app/scripts/bake_sandbox_base.py"
    ).read_text() == "old baker\n"
    assert not (tmp_path / "old/app/scripts/sandbox_bake_job.py").exists()
    assert (
        tmp_path / "dirty/app/scripts/bake_sandbox_base.py"
    ).read_text() == "dirty baker\n"
    assert (
        tmp_path / "dirty/app/scripts/sandbox_bake_job.py"
    ).read_text() == "dirty job\n"


def test_a_failed_team_harness_build_stops_the_paired_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release never goes out without the wheel because its script failed."""
    mod = _load()
    _stub_control_plane_build(monkeypatch, mod, built_commands=[])
    hosted_dir = tmp_path / ".hosted"
    sha = _init_hosted_repo(hosted_dir)
    (hosted_dir / "scripts" / "stage_team_harness.py").write_text("raise SystemExit(3)")
    context = tmp_path / "context"
    context.mkdir()

    with pytest.raises(subprocess.CalledProcessError, match="stage_team_harness"):
        mod._stage_control_plane(
            context,
            source_commit=_git(mod.REPO_ROOT, "rev-parse", "HEAD").strip(),
            hosted=mod.HostedPair(hosted_dir, sha, "production"),
        )


def test_paired_build_skips_commit_tag_shortcut_and_reuses_verified_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Paired builds never take the U-only commit-tag shortcut, and reuse through
    --build-record preserves alembic_head and build_private_commit."""
    mod = _load()
    base_ref = f"r.example/p/ge/runtime@sha256:{'1' * 64}"
    hosted_dir = tmp_path / ".hosted"
    sha1 = _init_hosted_repo(hosted_dir, hosted_marker="v1")

    # Paired mode without --build-record MUST build even if commit_tag exists.
    cmds: list[list[str]] = []
    digest = "sha256:" + "e" * 64
    _stub_control_plane_build(
        monkeypatch,
        mod,
        built_commands=cmds,
        digest=digest,
        registry={"r.example/p/ge/control-plane:rel-1": "sha256:" + "9" * 64},
    )
    rc = mod.main(
        [
            "control-plane",
            "--registry",
            "r.example/p/ge",
            "--image-version",
            "rel-1",
            "--base-ref",
            base_ref,
            "--hosted-dir",
            str(hosted_dir),
            "--hosted-sha",
            sha1,
            "--reuse",
            "--json",
        ]
    )
    assert rc == 0
    assert len(cmds) == 1
    built_row = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert built_row["alembic_head"] == "bbbb2222bbbb"

    # Now reuse that exact tag via --build-record without rebuilding.
    record_file = tmp_path / "record.json"
    record_file.write_text(
        json.dumps(
            [
                {
                    **built_row,
                    "build_source": built_row["commit"],
                    "build_private_commit": sha1,
                    "runner_contract": "c" * 64,
                }
            ]
        )
    )
    reuse_cmds: list[list[str]] = []
    _stub_control_plane_build(
        monkeypatch,
        mod,
        built_commands=reuse_cmds,
        registry={built_row["tag"]: digest},
    )
    rc_reuse = mod.main(
        [
            "control-plane",
            "--registry",
            "r.example/p/ge",
            "--image-version",
            "rel-2",
            "--base-ref",
            base_ref,
            "--hosted-dir",
            str(hosted_dir),
            "--hosted-sha",
            sha1,
            "--reuse",
            "--build-record",
            str(record_file),
            "--json",
        ]
    )
    assert rc_reuse == 0
    assert reuse_cmds == []
    reused_row = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert reused_row["ref"] == f"r.example/p/ge/control-plane@{digest}"
    assert reused_row["alembic_head"] == "bbbb2222bbbb"
    assert reused_row["build_private_commit"] == sha1


def test_paired_web_and_zero_fingerprints_isolate_hosted_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An H-only web change changes web's tag without changing zero's tag; an H-only
    Zero change changes zero's tag while comment-only edits stay normalized."""
    mod = _load()
    hosted_dir = tmp_path / ".hosted"
    sha1 = _init_hosted_repo(
        hosted_dir, web_marker="web-v1", zero_marker="export const z = 1;\n"
    )
    sha2 = _init_hosted_repo(
        hosted_dir, web_marker="web-v2", zero_marker="export const z = 1; // comment\n"
    )
    sha3 = _init_hosted_repo(
        hosted_dir, web_marker="web-v2", zero_marker="export const z = 2;\n"
    )

    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod, "apt_fingerprint", lambda *_a: "a" * 64)
    monkeypatch.setattr(
        mod,
        "offered_files",
        lambda _img: {"ca-certificates-bundle": "b" * 64},
    )
    monkeypatch.setattr(mod, "drop_older_local_copies", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "local_image_id", lambda *_a: None)

    def run_build(image_name: str, sha: str) -> str:
        _git(hosted_dir, "checkout", "--quiet", sha)

        def fake_call(cmd, *_a, **_k):
            actual = list(cmd)
            if actual and actual[0].endswith("retry_network.sh"):
                actual = actual[2:]
            meta = Path(actual[actual.index("--metadata-file") + 1])
            meta.write_text(json.dumps({"containerimage.digest": "sha256:" + "f" * 64}))
            return 0

        monkeypatch.setattr(mod.subprocess, "call", fake_call)
        rc = mod.main(
            [
                image_name,
                "--registry",
                "r.example/p/ge",
                "--hosted-dir",
                str(hosted_dir),
                "--hosted-sha",
                sha,
                "--json",
            ]
        )
        assert rc == 0
        return json.loads(capsys.readouterr().out.splitlines()[-1])["tag"]

    web1 = run_build("web", sha1)
    web2 = run_build("web", sha2)
    zero1 = run_build("zero", sha1)
    zero2 = run_build("zero", sha2)
    zero3 = run_build("zero", sha3)

    assert web1 != web2
    assert zero1 == zero2
    assert zero2 != zero3


@pytest.mark.parametrize("image_name", ["runtime", "plugin-run"])
def test_runtime_and_plugin_run_are_identical_with_or_without_hosted_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    image_name: str,
) -> None:
    """Public-only images never refuse --hosted-dir and produce identical tags and
    JSON rows whether .hosted is present or absent."""
    mod = _load()
    hosted_dir = tmp_path / ".hosted"
    sha = _init_hosted_repo(hosted_dir, hosted_marker="v1")

    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda *, allow_dirty: None)
    monkeypatch.setattr(mod, "apt_fingerprint", lambda *_a: "a" * 64)
    monkeypatch.setattr(mod, "drop_older_local_copies", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "local_image_id", lambda *_a: None)
    if image_name == "runtime":
        monkeypatch.setattr(mod, "harbor_fork_pin", lambda: object())
        monkeypatch.setattr(
            mod,
            "stage_harbor_wheels",
            lambda _pin, stage: (stage / "harbor.whl").write_bytes(b"h"),
        )
        monkeypatch.setattr(mod, "export_requirements", lambda *_a, **_k: "req\n")
        monkeypatch.setattr(mod, "_runner_contract", lambda: "c" * 64)
        monkeypatch.setattr(
            mod,
            "build_wheels",
            lambda _root, out: [out / "ge_core.whl"],
        )
        monkeypatch.setattr(
            mod,
            "write_manifest",
            lambda _w, out: (out / "manifest.json").write_text("{}"),
        )

    def run_once(extra_args: list[str]) -> dict[str, Any]:
        def fake_call(cmd, *_a, **_k):
            actual = list(cmd)
            if actual and actual[0].endswith("retry_network.sh"):
                actual = actual[2:]
            meta = Path(actual[actual.index("--metadata-file") + 1])
            meta.write_text(json.dumps({"containerimage.digest": "sha256:" + "7" * 64}))
            return 0

        monkeypatch.setattr(mod.subprocess, "call", fake_call)
        base_args = (
            ["--base-ref", f"r.example/p/ge/runtime@sha256:{'1' * 64}"]
            if image_name == "plugin-run"
            else []
        )
        rc = mod.main(
            [
                image_name,
                "--registry",
                "r.example/p/ge",
                *base_args,
                *extra_args,
                "--json",
            ]
        )
        assert rc == 0
        return json.loads(capsys.readouterr().out.splitlines()[-1])

    without_hosted = run_once([])
    with_hosted = run_once(
        [
            "--hosted-dir",
            str(hosted_dir),
            "--hosted-sha",
            sha,
            "--hosted-profile",
            "production",
        ]
    )
    assert with_hosted == without_hosted
    assert "private_commit" not in with_hosted
    assert "hosted_profile" not in with_hosted


def test_build_images_workflow_passes_hosted_flags_only_to_combined_images(
    tmp_path: Path,
) -> None:
    """build-images.yml passes --hosted-* only to control-plane/web/zero when
    HOSTED_PAIR is set, leaves runtime/plugin-run public-only, and warns on Zero."""
    import stat

    import yaml

    mod = _load()
    wf_path = mod.REPO_ROOT / ".github" / "workflows" / "build-images.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    (build_step,) = [
        s
        for s in wf["jobs"]["build"]["steps"]
        if s.get("name") == "Build and push the release images for this commit"
    ]
    hosted = tmp_path / "verified-hosted"
    recipe = hosted / "sandbox_image"
    recipe.mkdir(parents=True)
    (recipe / "install.sh").write_text("true\n")
    _git(hosted, "init", "-q")
    _git(hosted, "add", "sandbox_image")
    _git(hosted, "commit", "-qm", "verified recipe")
    priv_sha = _git(hosted, "rev-parse", "HEAD").strip()
    recipe_tree = _git(hosted, "rev-parse", "HEAD:sandbox_image").strip()

    def run_step(
        pair_json: str,
        *,
        fail_zero: bool = False,
        fail_sandbox_gateway: bool = False,
    ) -> tuple[dict[str, list[str]], dict[str, Any], str]:
        """Run the image assembly step with the paired checkout when selected."""
        run_dir = tmp_path / f"run_{bool(pair_json)}_{fail_zero}_{fail_sandbox_gateway}"
        run_dir.mkdir(parents=True, exist_ok=True)
        if pair_json:
            _git(run_dir, "clone", "-q", str(hosted), ".hosted")
        bin_dir = run_dir / "bin"
        bin_dir.mkdir()
        calls_log = run_dir / "calls.jsonl"
        uv_stub = bin_dir / "uv"
        uv_stub.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "argv = sys.argv[1:]\n"
            "img = argv[3]\n"
            f"with open({str(calls_log)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'image': img, 'args': argv[4:]}) + '\\n')\n"
            f"if {fail_zero!r} and img == 'zero':\n"
            "    raise SystemExit(1)\n"
            f"if {fail_sandbox_gateway!r} and img == 'sandbox-gateway':\n"
            "    raise SystemExit(1)\n"
            "row = {\n"
            "    'image': img, 'tag': f'r/{img}:t',\n"
            "    'ref': f'r/{img}@sha256:' + 'a' * 64, 'commit': 'c' * 40,\n"
            "}\n"
            "if img == 'control-plane' and '--hosted-dir' in argv:\n"
            "    row['alembic_head'] = 'b4d81f6a27ce,b6f2c8d41a90'\n"
            "print(json.dumps(row))\n",
            encoding="utf-8",
        )
        uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)
        runner_temp = run_dir / "temp"
        runner_temp.mkdir()
        (runner_temp / "previous-hosted-image-build.json").write_text("[]")
        done = subprocess.run(
            ["bash", "-c", build_step["run"]],
            cwd=run_dir,
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(runner_temp),
                "COMMIT": "c" * 40,
                "GITHUB_RUN_ID": "99",
                "GITHUB_RUN_ATTEMPT": "1",
                "HOSTED_PAIR": pair_json,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        calls = {
            row["image"]: row["args"]
            for row in (json.loads(line) for line in calls_log.read_text().splitlines())
        }
        record = json.loads((runner_temp / "hosted-image-build.json").read_text())
        return calls, record, done.stdout

    pair_payload = json.dumps(
        {
            "release_id": "99-1",
            "public": {
                "repository": "standard-envs/standard-environments",
                "sha": "c" * 40,
                "check_run_id": 1,
            },
            "private": {
                "repository": "standard-envs/standard-environments-cloud",
                "sha": priv_sha,
                "check_run_id": 2,
            },
        }
    )

    paired_calls, paired_record, _ = run_step(pair_payload)
    for pub_img in ("runtime", "plugin-run"):
        assert "--hosted-dir" not in paired_calls[pub_img]
    for comb_img in ("control-plane", "web", "zero", "sandbox-gateway"):
        args = paired_calls[comb_img]
        assert args[args.index("--hosted-dir") + 1] == ".hosted"
        assert args[args.index("--hosted-sha") + 1] == priv_sha
        assert args[args.index("--hosted-profile") + 1] == "production"
    assert (
        paired_calls["sandbox-gateway"][
            paired_calls["sandbox-gateway"].index("--registry") + 1
        ]
        == "us-east1-docker.pkg.dev/general-envs-poc-20260824/sandbox-gateway"
    )
    cp_rows = [r for r in paired_record["images"] if r["image"] == "control-plane"]
    assert cp_rows[0]["alembic_head"] == "b4d81f6a27ce,b6f2c8d41a90"
    assert paired_record["sandbox_recipe_tree"] == recipe_tree

    # Zero failure stays warning-only (Q3 ruling).
    _, zero_warn_record, _ = run_step(pair_payload, fail_zero=True)
    assert all(r["image"] != "zero" for r in zero_warn_record["images"])

    # A failed sandbox-gateway build or push warns and leaves the app images intact.
    _, gw_warn_record, gw_stdout = run_step(pair_payload, fail_sandbox_gateway=True)
    assert "Sandbox gateway image not built" in gw_stdout
    assert {r["image"] for r in gw_warn_record["images"]} == {
        "runtime",
        "control-plane",
        "web",
        "plugin-run",
        "zero",
    }

    # Public-only run passes no --hosted-* flags to any image.
    pub_calls, pub_record, _ = run_step("")
    assert "sandbox-gateway" not in pub_calls
    assert all("--hosted-dir" not in a for a in pub_calls.values())
    assert "pair" not in pub_record
    assert "sandbox_recipe_tree" not in pub_record


def test_sandbox_gateway_content_tag_tracks_staged_inputs(tmp_path: Path) -> None:
    """Content tag stays stable across app commits and moves on gateway input edits."""
    mod = _load()
    ctx = tmp_path / "ctx"
    (ctx / "stage").mkdir(parents=True)
    (ctx / "ge_hosted" / "sandbox_gateway").mkdir(parents=True)
    (ctx / "stage" / "requirements.txt").write_text("starlette==1.6.0\n")
    (ctx / "ge_hosted" / "sandbox_gateway" / "main.py").write_text("v1\n")

    first = mod._sandbox_gateway_content_tag("r/sandbox-gateway", ctx)
    second = mod._sandbox_gateway_content_tag("r/sandbox-gateway", ctx)
    (ctx / "ge_hosted" / "sandbox_gateway" / "main.py").write_text("v2\n")
    changed = mod._sandbox_gateway_content_tag("r/sandbox-gateway", ctx)

    assert first.startswith("r/sandbox-gateway:content-")
    assert first == second
    assert changed != first


def test_merge_hashed_requirements_keeps_higher_pin_with_hashes() -> None:
    """Overlapping pins keep the newer hash block and reject wheel pin conflicts."""
    from packaging.version import Version

    mod = _load()
    public_reqs = (
        "certifi==2026.10.19 \\\n"
        "    --hash=sha256:1111\n"
        "google-auth==2.63.7 \\\n"
        "    --hash=sha256:2222\n"
    )
    private_reqs = (
        "certifi==2026.11.20 \\\n"
        "    --hash=sha256:3333\n"
        "starlette==1.6.0 \\\n"
        "    --hash=sha256:4444\n"
    )

    merged = mod.merge_hashed_requirements(public_reqs, private_reqs)

    assert "certifi==2026.11.20" in merged
    assert "sha256:3333" in merged
    assert "certifi==2026.10.19" not in merged
    assert "google-auth==2.63.7" in merged
    assert "starlette==1.6.0" in merged
    with pytest.raises(ValueError, match="pin mismatch for requests"):
        mod.merge_hashed_requirements(
            "requests==2.34.2 \\\n    --hash=sha256:1111\n",
            "requests==2.35.0 \\\n    --hash=sha256:2222\n",
            exact_pins={"requests": Version("2.34.2")},
        )


def test_merge_hashed_requirements_unions_markers_across_exports_only() -> None:
    """Across exports markers union while preserving pins, extras, and hashes."""
    mod = _load()

    # One side unmarked -> unconditional, merging unique hashes with real continuations.
    unmarked = mod.merge_hashed_requirements(
        "cffi[x]==1.17.1 ; platform_python_implementation != 'PyPy' \\\n"
        "    --hash=sha256:1111 \\\n"
        "    --hash=sha256:2222\n",
        "cffi[y]==1.17.1 \\\n    --hash=sha256:2222 \\\n    --hash=sha256:3333\n",
        exact_pins={},
    )
    assert unmarked == (
        "cffi[x,y]==1.17.1 \\\n"
        "    --hash=sha256:1111 \\\n"
        "    --hash=sha256:2222 \\\n"
        "    --hash=sha256:3333\n"
    )

    # Both sides marked differently -> (a) or (b) with unique hashes merged.
    both_marked = mod.merge_hashed_requirements(
        "foo==1.0 ; sys_platform == 'linux' \\\n"
        "    --hash=sha256:1111 \\\n"
        "    --hash=sha256:2222\n",
        "foo==1.0 ; python_version >= '3.12' \\\n"
        "    --hash=sha256:2222 \\\n"
        "    --hash=sha256:3333\n",
        exact_pins={},
    )
    assert both_marked == (
        'foo==1.0; sys_platform == "linux" or python_version >= "3.12" \\\n'
        "    --hash=sha256:1111 \\\n"
        "    --hash=sha256:2222 \\\n"
        "    --hash=sha256:3333\n"
    )

    # Equal markers stay unchanged without extra parentheses.
    equal = mod.merge_hashed_requirements(
        "bar==1.0 ; sys_platform == 'linux' \\\n    --hash=sha256:aaaa\n",
        "bar==1.0 ; sys_platform == 'linux' \\\n    --hash=sha256:bbbb\n",
        exact_pins={},
    )
    assert equal == (
        'bar==1.0; sys_platform == "linux" \\\n'
        "    --hash=sha256:aaaa \\\n"
        "    --hash=sha256:bbbb\n"
    )

    # Different versions with different markers keep the higher pin and union extras.
    low_then_high = mod.merge_hashed_requirements(
        "baz[e]==1.0 ; sys_platform == 'linux' \\\n    --hash=sha256:1111\n",
        "baz[f]==2.0 ; python_version >= '3.12' \\\n    --hash=sha256:2222\n",
        exact_pins={},
    )
    assert low_then_high == (
        'baz[e,f]==2.0; sys_platform == "linux" or python_version >= "3.12" \\\n'
        "    --hash=sha256:2222\n"
    )
    high_then_low = mod.merge_hashed_requirements(
        "baz[f]==2.0 ; python_version >= '3.12' \\\n    --hash=sha256:2222\n",
        "baz[e]==1.0 ; sys_platform == 'linux' \\\n    --hash=sha256:1111\n",
        exact_pins={},
    )
    assert high_then_low == (
        'baz[e,f]==2.0; python_version >= "3.12" or sys_platform == "linux" \\\n'
        "    --hash=sha256:2222\n"
    )

    # Duplicate equal marker in the second export does not repeat it in the union.
    dup_second = mod.merge_hashed_requirements(
        "qux==1.0 ; sys_platform == 'linux' \\\n    --hash=sha256:1111\n",
        "qux==1.0 ; python_version >= '3.12' \\\n    --hash=sha256:2222\n"
        "qux==1.0 ; python_version >= '3.12' \\\n    --hash=sha256:3333\n",
        exact_pins={},
    )
    assert dup_second == (
        'qux==1.0; sys_platform == "linux" or python_version >= "3.12" \\\n'
        "    --hash=sha256:1111 \\\n"
        "    --hash=sha256:2222 \\\n"
        "    --hash=sha256:3333\n"
    )

    # Conflicting markers inside a single export still raise ValueError.
    with pytest.raises(ValueError, match="conflicting markers for foo"):
        mod.merge_hashed_requirements(
            "foo==1.0 ; sys_platform == 'linux' \\\n    --hash=sha256:1111\n"
            "foo==2.0 ; python_version >= '3.12' \\\n    --hash=sha256:2222\n",
            "",
            exact_pins={},
        )
    with pytest.raises(ValueError, match="conflicting markers for foo"):
        mod.merge_hashed_requirements(
            "",
            "foo==1.0 ; sys_platform == 'linux' \\\n    --hash=sha256:1111\n"
            "foo==2.0 \\\n    --hash=sha256:2222\n",
            exact_pins={},
        )


def test_sandbox_gateway_reuse_checks_build_record_and_keeps_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reuse with --build-record verifies the ref and preserves original source."""
    import argparse

    mod = _load()
    hosted_dir = tmp_path / "hosted"
    (hosted_dir / "ge_hosted" / "sandbox_gateway").mkdir(parents=True)
    (hosted_dir / "ge_hosted" / "__init__.py").write_text("")
    (hosted_dir / "ge_hosted" / "sandbox_gateway" / "Dockerfile").write_text(
        "FROM scratch\n"
    )
    (hosted_dir / "ge_hosted" / "sandbox_gateway" / "main.py").write_text("x = 1\n")
    pair = mod.HostedPair(hosted_dir, "b" * 40, "production", allow_dirty=True)
    monkeypatch.setattr(mod, "resolve_hosted_pair", lambda *a, **kw: pair)
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda cmd, **kw: (
            subprocess.CompletedProcess(
                cmd, 0, stdout="starlette==1.6.0 \\\n    --hash=sha256:1111\n"
            )
            if cmd[0] == "uv" and cmd[1] == "export"
            else (
                (
                    Path(cmd[cmd.index("--out-dir") + 1])
                    / "ge_cloud_run_identity-0.1.0-py3-none-any.whl"
                ).write_bytes(b"whl")
                if cmd[0] == "uv" and cmd[1] == "build"
                else subprocess.CompletedProcess(cmd, 0, stdout="")
            )
        ),
    )
    repo = "r/sandbox-gateway/sandbox-gateway"
    held_ref = f"{repo}@sha256:" + "9" * 64
    orig_src = "1" * 40
    orig_priv = "2" * 40
    monkeypatch.setattr(mod, "pushed_reference", lambda tag: held_ref)
    monkeypatch.setattr(mod, "add_tag", lambda *a: None)
    monkeypatch.setattr(
        mod,
        "_matched_record_row",
        lambda *a, **kw: {
            "ref": held_ref,
            "build_source": orig_src,
            "build_private_commit": orig_priv,
        },
    )
    record = tmp_path / "record.json"
    record.write_text("[]")
    args = argparse.Namespace(
        image="sandbox-gateway",
        hosted_dir=hosted_dir,
        hosted_sha="b" * 40,
        hosted_profile="production",
        allow_dirty=True,
        registry="r/sandbox-gateway",
        image_version="sha-" + "c" * 40,
        print_only=False,
        reuse=True,
        no_push=False,
        build_record=record,
        json=True,
    )

    rc = mod._build_sandbox_gateway(args, "c" * 40)

    assert rc == 0
    row = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert row["ref"] == held_ref
    assert row["build_source"] == orig_src
    assert row["build_private_commit"] == orig_priv
    # Mismatched record row must NOT reuse (falls through to buildx).
    monkeypatch.setattr(mod, "_matched_record_row", lambda *a, **kw: None)
    buildx_calls: list[list[str]] = []
    monkeypatch.setattr(
        mod.subprocess,
        "call",
        lambda cmd: (buildx_calls.append(cmd), 1)[1],
    )
    assert mod._build_sandbox_gateway(args, "c" * 40) == 1
    assert buildx_calls and "buildx" in buildx_calls[0]


def test_dirty_web_build_passes_core_sha_and_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dirty paired web build stages with --core-sha and --live, never
    --private-commit; a clean build keeps --private-commit and omits --live."""
    mod = _load()
    hosted_dir = tmp_path / ".hosted"
    sha = _init_hosted_repo(hosted_dir, web_marker="web-v1")
    core_sha = _git(mod.REPO_ROOT, "rev-parse", "HEAD").strip()
    seen: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        """Record assemble_web_zero.py invocations and run the rest for real."""
        if (
            isinstance(cmd, list)
            and cmd
            and str(cmd[1]).endswith("assemble_web_zero.py")
        ):
            seen.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    for dirty in (True, False):
        pair = mod.HostedPair(
            root=hosted_dir, sha=sha, profile="production", allow_dirty=dirty
        )
        mod._stage_web(tmp_path / f"ctx-{dirty}", source_commit=core_sha, hosted=pair)

    dirty_cmd, clean_cmd = seen
    assert "--core-sha" in dirty_cmd
    assert dirty_cmd[dirty_cmd.index("--core-sha") + 1] == core_sha
    assert "--live" in dirty_cmd
    assert "--private-commit" not in dirty_cmd
    assert "--core-sha" in clean_cmd
    assert clean_cmd[clean_cmd.index("--core-sha") + 1] == core_sha
    assert clean_cmd[clean_cmd.index("--private-commit") + 1] == sha
    assert "--live" not in clean_cmd


def test_resolve_hosted_pair_refuses_head_mismatch_when_clean(tmp_path: Path) -> None:
    """Clean paired builds refuse --hosted-sha when the checkout HEAD differs."""
    module = _load()
    hosted = tmp_path / "hosted"
    hosted.mkdir()
    _git(hosted, "init", "-b", "main")
    _git(hosted, "config", "user.name", "Test")
    _git(hosted, "config", "user.email", "test@example.com")
    (hosted / "marker.txt").write_text("first\n", encoding="utf-8")
    _git(hosted, "add", "marker.txt")
    _git(hosted, "commit", "-m", "first")
    first_sha = _git(hosted, "rev-parse", "HEAD").strip()

    (hosted / "marker.txt").write_text("second\n", encoding="utf-8")
    _git(hosted, "add", "marker.txt")
    _git(hosted, "commit", "-m", "second")

    with pytest.raises(SystemExit, match="expected --hosted-sha"):
        module.resolve_hosted_pair(hosted, first_sha, "production", allow_dirty=False)


def test_staged_alembic_head_leaves_staged_tree_unchanged(tmp_path: Path) -> None:
    """Reading staged_alembic_head reads HEAD without writing __pycache__."""
    mod = _load()
    migrations = tmp_path / "migrations"
    versions = migrations / "versions"
    versions.mkdir(parents=True)
    (migrations / "env.py").write_text("# env\n", encoding="utf-8")
    (versions / "0001_core.py").write_text(
        'revision = "aaaa1111aaaa"\ndown_revision = None\n', encoding="utf-8"
    )
    (versions / "0002_hosted.py").write_text(
        'revision = "bbbb2222bbbb"\ndown_revision = None\n'
        'branch_labels = ("hosted",)\n',
        encoding="utf-8",
    )
    (migrations / "HEAD").write_text("bbbb2222bbbb\naaaa1111aaaa\n", encoding="utf-8")

    before_paths = sorted(
        p.relative_to(migrations).as_posix() for p in migrations.rglob("*")
    )
    before_digest = mod._directory_digest(migrations)

    head = mod.staged_alembic_head(migrations)

    after_paths = sorted(
        p.relative_to(migrations).as_posix() for p in migrations.rglob("*")
    )
    after_digest = mod._directory_digest(migrations)
    assert head == "aaaa1111aaaa,bbbb2222bbbb"
    assert after_paths == before_paths
    assert after_digest == before_digest


def test_paired_control_plane_default_runtime_tag_uses_public_sha_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Paired control-plane without --image-version/--base-ref uses runtime:<pub>."""
    mod = _load()
    hosted_dir = tmp_path / ".hosted"
    priv_sha = _init_hosted_repo(hosted_dir, hosted_marker="v1")
    pub_sha = _git(mod.REPO_ROOT, "rev-parse", "HEAD").strip()
    expected_runtime_tag = f"r.example/p/ge/runtime:{pub_sha[:12]}"
    runtime_digest = f"r.example/p/ge/runtime@sha256:{'a' * 64}"

    seen_refs: list[str] = []

    def fake_pushed_reference(tag: str) -> str | None:
        seen_refs.append(tag)
        if tag == expected_runtime_tag:
            return runtime_digest
        return None

    push_cmds: list[list[str]] = []
    _stub_control_plane_build(monkeypatch, mod, built_commands=push_cmds)
    monkeypatch.setattr(mod, "pushed_reference", fake_pushed_reference)

    rc = mod.main(
        [
            "control-plane",
            "--registry",
            "r.example/p/ge",
            "--hosted-dir",
            str(hosted_dir),
            "--hosted-sha",
            priv_sha,
            "--json",
        ]
    )
    assert rc == 0
    assert seen_refs == [expected_runtime_tag]
    assert f"BASE={runtime_digest}" in push_cmds[0]
    row = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert row["private_commit"] == priv_sha

    # --no-push without --image-version/--base-ref also uses runtime:<pub12>.
    nopush_cmds: list[list[str]] = []
    _stub_control_plane_build(monkeypatch, mod, built_commands=nopush_cmds)
    rc_np = mod.main(
        [
            "control-plane",
            "--registry",
            "r.example/p/ge",
            "--no-push",
            "--hosted-dir",
            str(hosted_dir),
            "--hosted-sha",
            priv_sha,
        ]
    )
    assert rc_np == 0
    assert f"BASE={expected_runtime_tag}" in nopush_cmds[0]
    assert (
        f"r.example/p/ge/control-plane:{pub_sha[:12]}-{priv_sha[:12]}" in nopush_cmds[0]
    )
