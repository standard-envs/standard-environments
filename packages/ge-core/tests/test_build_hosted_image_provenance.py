"""Debian package fingerprints and trusted hosted-image provenance."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hosted_image_test_support import (
    SCRIPTS,
    _commit,
    _git,
    _load,
    _zero_repo,
)
from hosted_image_test_support import (
    _no_host_images as _no_host_images,
)


def _record_build(
    path: Path, tag: str, ref: str, source: str, contract: str | None = None
) -> None:
    """Store the builder's receipt fields needed for content reuse."""
    row = {"tag": tag, "ref": ref, "build_source": source}
    if contract is not None:
        row["runner_contract"] = contract
    path.write_text(json.dumps([row]))


@pytest.fixture(scope="module")
def control_plane_builder() -> Any:
    """Load the shared image builder once for control-plane provenance tests."""
    return _load()


def test_bake_controller_changes_context_but_guest_recipe_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control_plane_builder: Any
) -> None:
    """Private guest-only changes reuse the image; controller changes do not."""
    mod = control_plane_builder
    monkeypatch.setattr(mod, "_archive", lambda *_args: None)
    monkeypatch.setattr(mod, "_run_hosted_script", lambda *_args: None)
    monkeypatch.setattr(mod, "plugin_paths", lambda: ())
    hosted = tmp_path / "hosted"
    hosted.mkdir()
    _git(hosted, "init", "-q")
    (hosted / "ge_hosted").mkdir()
    (hosted / "ge_hosted/__init__.py").write_text("")
    (hosted / "scripts").mkdir()
    controller = hosted / "scripts" / "sandbox_bake_job.py"
    controller.write_text("controller v1\n")
    recipe = hosted / "sandbox_image" / "install.sh"
    recipe.parent.mkdir()
    recipe.write_text("recipe v1\n")
    _git(hosted, "add", "ge_hosted", "scripts/sandbox_bake_job.py", "sandbox_image")
    _git(hosted, "commit", "-qm", "initial inputs")

    def context_digest(label: str) -> str:
        """Stage the selected revision and hash the real control-plane context."""
        sha = _git(hosted, "rev-parse", "HEAD").strip()
        context = tmp_path / label
        context.mkdir()
        mod._stage_app(context, hosted=mod.HostedPair(hosted, sha, "production"))
        (context / "runner-code").mkdir()
        (context / "runner-code/runner-contract.json").write_text(
            json.dumps({"contract": "same", "source_commit": "public"})
        )
        return mod.control_plane_context(context, "public")[0]

    initial = context_digest("initial")
    recipe.write_text("recipe v2\n")
    _git(hosted, "add", "sandbox_image/install.sh")
    _git(hosted, "commit", "-qm", "recipe")
    assert context_digest("recipe") == initial
    controller.write_text("controller v2\n")
    _git(hosted, "add", "scripts/sandbox_bake_job.py")
    _git(hosted, "commit", "-qm", "controller")
    assert context_digest("controller") != initial


def test_a_control_plane_hit_requires_the_baked_runner_contract(
    tmp_path, monkeypatch, capsys, control_plane_builder: Any
) -> None:
    """Contract and staged-file changes rename the image; a mismatched hit builds."""
    mod = control_plane_builder
    row = mod.IMAGES["control-plane"]
    _git(tmp_path, "init", "-q")
    _commit(tmp_path, "scripts/hosted_image_apt.sh", "apt program")
    _commit(tmp_path, "Dockerfile", row.dockerfile.read_text())
    parent = _git(tmp_path, "rev-parse", "HEAD").strip()
    _commit(tmp_path, "README.md", "release")
    source = _git(tmp_path, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    record = tmp_path / ".git" / "hosted-build.json"
    contract = ["old-contract"]
    application = ["unchanged app"]
    registry: dict[str, str] = {}
    builds: list[str] = []
    aliases: list[tuple[str, str]] = []

    def stage(context: Path) -> None:
        """Stage the runner contract and ordinary application bytes independently."""
        (context / "app.py").write_text(application[0])
        (context / "runner-code").mkdir()
        (context / "runner-code/runner-contract.json").write_text(
            json.dumps({"contract": contract[0], "source_commit": source})
        )

    def build(command: list[str]) -> int:
        """Capture the requested tag and return a pushed digest."""
        builds.append(command[command.index("--tag") + 1])
        Path(command[command.index("--metadata-file") + 1]).write_text(
            json.dumps({"containerimage.digest": "sha256:" + "f" * 64})
        )
        return 0

    monkeypatch.setitem(
        mod.IMAGES,
        "control-plane",
        replace(row, dockerfile=tmp_path / "Dockerfile", stage=stage),
    )
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda **_: None)
    monkeypatch.setattr(mod, "apt_fingerprint", lambda *_: "e" * 64, raising=False)
    monkeypatch.setattr(mod, "pushed_reference", registry.get)
    monkeypatch.setattr(mod, "add_tag", lambda ref, tag: aliases.append((ref, tag)))
    monkeypatch.setattr(mod.subprocess, "call", build)
    args = [
        "control-plane",
        "--registry",
        "r/ge",
        "--reuse",
        "--image-version",
        "sha-abc",
        "--base-ref",
        "r/ge/runtime@sha256:" + "c" * 64,
        "--build-record",
        str(record),
        "--json",
    ]
    assert mod.main(args) == 0
    first = builds[-1]
    assert ":content-" in first
    registry[first] = "r/ge/control-plane@sha256:" + "f" * 64
    _record_build(record, first, registry[first], parent, contract[0])
    assert mod.main(args) == 0
    assert len(builds) == 1 and len(aliases) == 1
    assert (
        json.loads(capsys.readouterr().out.splitlines()[-1])["build_source"] == parent
    )
    unrelated = _git(tmp_path, "commit-tree", "HEAD^{tree}", "-m", "other root").strip()
    _record_build(record, first, registry[first], unrelated, contract[0])
    assert mod.main(args) == 0
    assert builds == [first, first] and len(aliases) == 1
    contract[0] = "new-contract"
    assert mod.main(args) == 0
    second = builds[-1]
    assert ":content-" in second and second != first
    registry[second] = registry[first]
    _record_build(record, second, registry[second], parent, "old-contract")
    assert mod.main(args) == 0
    assert builds == [first, first, second, second] and len(aliases) == 1
    _record_build(record, second, registry[second], parent, contract[0])
    assert mod.main(args) == 0
    assert builds == [first, first, second, second] and len(aliases) == 2
    application[0] = "changed app"
    assert mod.main(args) == 0
    third = builds[-1]
    assert ":content-" in third and third not in (first, second)
    assert builds == [first, first, second, second, third] and len(aliases) == 2
    emitted = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert emitted["runner_contract"] == "new-contract"
    assert emitted["tag"] == third


@pytest.mark.parametrize("name", ["web", "plugin-run"])
def test_a_debian_image_builds_when_its_inputs_change_or_are_unknown(
    name: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    """A hit retags without buildx, and a new ABI or uncertain package plan builds."""
    mod = _load()
    _git(tmp_path, "init", "-q")
    _commit(tmp_path, "src/entry", "source")
    _commit(tmp_path, "scripts/hosted_image_apt.sh", "apt program")
    _commit(tmp_path, "Dockerfile", "FROM base")
    if name == "plugin-run":
        manifest = json.loads((mod.REPO_ROOT / "web/package.json").read_text())
        _commit(
            tmp_path,
            "web/package.json",
            json.dumps({"packageManager": manifest["packageManager"]}),
        )
    origin = _git(tmp_path, "rev-parse", "HEAD").strip()
    record = tmp_path / ".git" / "hosted-build.json"
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    row = mod.IMAGES[name]
    monkeypatch.setitem(
        mod.IMAGES,
        name,
        replace(
            row,
            dockerfile=tmp_path / "Dockerfile",
            inputs=("src",),
            stage=lambda _: None,
        ),
    )
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda **_: None)
    apt = ["a" * 64]

    def fingerprint(*_) -> str:
        """Return the resolved package fingerprint or report that it is unknown."""
        if not apt[0]:
            raise ValueError("unknown apt input")
        return apt[0]

    monkeypatch.setattr(mod, "apt_fingerprint", fingerprint)
    registry: dict[str, str] = {}
    monkeypatch.setattr(mod, "pushed_reference", registry.get)
    aliases: list[tuple[str, str]] = []
    monkeypatch.setattr(mod, "add_tag", lambda ref, tag: aliases.append((ref, tag)))
    builds: list[list[str]] = []

    def build(command: list[str]) -> int:
        """Capture the command and record a digest as buildx would."""
        builds.append(command)
        Path(command[command.index("--metadata-file") + 1]).write_text(
            json.dumps({"containerimage.digest": "sha256:" + "f" * 64})
        )
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)
    monkeypatch.setenv("NEXT_PUBLIC_GE_ZERO_URL", "https://old.example.test")
    args = [
        name,
        "--registry",
        "r/ge",
        "--reuse",
        "--image-version",
        "sha-abc",
        "--build-record",
        str(record),
    ]
    if name == "plugin-run":
        args.extend(["--base-ref", "r/ge/runtime@sha256:" + "b" * 64])
    assert mod.main(args) == 0
    first = builds[0][builds[0].index("--tag") + 1]
    assert ":content-" in first
    ref = f"r/ge/{name}@sha256:" + "f" * 64
    registry[first] = ref
    _record_build(record, first, ref, origin)
    _commit(tmp_path, "ignored/test.py", "test only")
    assert mod.main(args) == 0
    assert len(builds) == 1 and aliases == [(ref, f"r/ge/{name}:sha-abc")]

    if name == "web":
        monkeypatch.setenv("NEXT_PUBLIC_GE_ZERO_URL", "https://new.example.test")
        expected = "NEXT_PUBLIC_GE_ZERO_URL=https://new.example.test"
    else:
        base = "r/ge/runtime@sha256:" + "c" * 64
        args[-1] = base
        expected = f"BASE={base}"
    assert mod.main(args) == 0
    second = builds[-1][builds[-1].index("--tag") + 1]
    assert second != first and expected in builds[-1]
    apt[0] = "d" * 64
    assert mod.main(args) == 0
    third = builds[-1][builds[-1].index("--tag") + 1]
    assert third not in (first, second) and f"GE_APT_PLAN_SHA256={apt[0]}" in builds[-1]
    registry[third] = ref
    _record_build(record, third, ref, origin)
    row = mod.IMAGES[name]
    monkeypatch.setitem(
        mod.IMAGES,
        name,
        replace(row, apt_packages=(*row.apt_packages, "already-installed")),
    )
    assert mod.main(args) == 0
    fourth = builds[-1][builds[-1].index("--tag") + 1]
    assert fourth not in (first, second, third)
    registry[fourth] = ref
    _record_build(record, fourth, ref, origin)
    _commit(tmp_path, "scripts/hosted_image_apt.sh", "updated apt program")
    assert mod.main(args) == 0
    fifth = builds[-1][builds[-1].index("--tag") + 1]
    assert fifth not in (first, second, third, fourth)
    _record_build(record, fifth, ref, origin)

    def refuse_content_tag(tag: str) -> str | None:
        """Simulate a registry failure after the package plan was resolved."""
        if tag == fifth:
            raise SystemExit("registry unavailable during content lookup")
        return registry.get(tag)

    monkeypatch.setattr(mod, "pushed_reference", refuse_content_tag)
    capsys.readouterr()
    assert mod.main(args) == 0
    assert builds[-1][builds[-1].index("--tag") + 1] == f"r/ge/{name}:sha-abc"
    assert "registry unavailable during content lookup" in capsys.readouterr().err
    assert f"GE_APT_PLAN_SHA256={apt[0]}" in builds[-1]

    apt[0] = ""
    assert mod.main(args) == 0
    assert builds[-1][builds[-1].index("--tag") + 1] == f"r/ge/{name}:sha-abc"
    assert not any(arg.startswith("GE_APT_PLAN_SHA256=") for arg in builds[-1])
    if name == "plugin-run":
        assert f"BASE={base}" in builds[-1]
        before = len(builds)
        registry["r/ge/runtime:sha-abc"] = base
        with pytest.raises(SystemExit, match="runtime release digest is unavailable"):
            mod.main(args[:-2])
        assert len(builds) == before


@pytest.mark.parametrize("name", ["runtime", "web"])
def test_the_debian_runtime_build_refreshes_ca_certificates(name: str) -> None:
    """The Dockerfile's package list still includes the runtime CA bundle."""
    mod = _load()
    command = mod.build_command(
        mod.IMAGES[name], "r/ge/app:sha-abc", "abc", Path("context"), push=True
    )
    packages = next(arg for arg in command if arg.startswith("GE_APT_PACKAGES="))
    assert "ca-certificates" in packages.split("=", 1)[1].split()


def test_the_plugin_run_build_installs_jq() -> None:
    """The plugin-run image carries jq on PATH for the pre-push gate."""
    mod = _load()
    command = mod.build_command(
        mod.IMAGES["plugin-run"], "r/ge/app:sha-abc", "abc", Path("context"), push=True
    )
    packages = next(arg for arg in command if arg.startswith("GE_APT_PACKAGES="))
    assert "jq" in packages.split("=", 1)[1].split()


def test_the_runtime_build_installs_openssh_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared runtime image installs openssh-client and hashes it in its tag."""
    mod = _load()
    runtime = mod.IMAGES["runtime"]
    assert "openssh-client" in runtime.apt_packages

    apt_digest = "a" * 64
    command = mod.build_command(
        runtime,
        "r/ge/runtime:sha-abc",
        "abc",
        tmp_path,
        push=True,
        apt_digest=apt_digest,
    )
    packages = next(arg for arg in command if arg.startswith("GE_APT_PACKAGES="))
    assert "openssh-client" in packages.split("=", 1)[1].split()
    assert f"GE_APT_PLAN_SHA256={apt_digest}" in command

    probed: list[tuple[str, ...]] = []

    def fake_fingerprint(image: Any, _base: str | None, _program: bytes) -> str:
        """Capture the requested apt packages and return a fixed plan digest."""
        probed.append(tuple(image.apt_packages))
        return apt_digest

    monkeypatch.setattr(mod, "apt_fingerprint", fake_fingerprint)
    monkeypatch.setattr(mod, "_stage_image", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        mod, "control_plane_context", lambda _ctx, _src: ("ctx-hash", "contract-hash")
    )

    with_ssh, digest, _, _ = mod.prepare_debian_content(
        runtime, tmp_path, "0" * 40, {}, None, b"#!/bin/sh\n"
    )
    without_ssh, _, _, _ = mod.prepare_debian_content(
        replace(
            runtime,
            apt_packages=tuple(
                p for p in runtime.apt_packages if p != "openssh-client"
            ),
        ),
        tmp_path,
        "0" * 40,
        {},
        None,
        b"#!/bin/sh\n",
    )
    assert digest == apt_digest
    assert "openssh-client" in probed[0]
    assert with_ssh is not None and with_ssh.startswith("content-")
    assert with_ssh != without_ssh


@pytest.mark.parametrize("record_state", ["missing", "expired", "mismatched", "deploy"])
def test_build_rebuilds_a_registry_hit_without_a_matching_record(
    record_state: str, tmp_path: Path, monkeypatch
) -> None:
    """A registry alias cannot authorize reuse during Build."""
    mod = _load()
    repo = "r/ge/web"
    mutable = f"{repo}:content-" + "a" * 64
    record = tmp_path / "previous.json"
    if record_state == "mismatched":
        _record_build(record, mutable, f"{repo}@sha256:" + "d" * 64, "e" * 40)
    elif record_state == "expired":
        record.write_text("[]")
    inspected = []

    def inspect(tag: str) -> str | None:
        """Return an image for the content alias, even without a build record."""
        inspected.append(tag)
        return f"{repo}@sha256:" + "b" * 64 if tag == mutable else None

    def build(command: list[str]) -> int:
        """Write the fresh image's digest as buildx would."""
        Path(command[command.index("--metadata-file") + 1]).write_text(
            json.dumps({"containerimage.digest": "sha256:" + "c" * 64})
        )
        return 0

    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda **_: None)
    monkeypatch.setattr(
        mod,
        "prepare_debian_content",
        lambda *_: (mutable.split(":")[1], "d" * 64, None, False),
    )
    monkeypatch.setattr(mod, "pushed_reference", inspect)
    monkeypatch.setattr(
        mod, "add_tag", lambda *_: pytest.fail("untrusted image retagged")
    )
    monkeypatch.setattr(mod.subprocess, "call", build)
    row = mod.IMAGES["web"]
    monkeypatch.setitem(mod.IMAGES, "web", replace(row, stage=lambda _: None))
    args = ["web", "--registry", "r/ge", "--image-version", "sha-new", "--reuse"]
    if record_state != "deploy":
        args.extend(["--build-record", str(record)])
    assert mod.main(args) == 0
    assert (
        inspected
        == {
            "missing": [],
            "expired": [],
            "mismatched": [mutable],
            "deploy": [f"{repo}:sha-new"],
        }[record_state]
    )


@pytest.mark.parametrize("image", ["control-plane", "web", "plugin-run"])
def test_deploy_reuses_an_existing_debian_release_without_probing(
    image: str, monkeypatch, capsys
) -> None:
    """Deploy resolves its exact release digest before probing or staging a build."""
    mod = _load()
    tag = f"r/ge/{image}:sha-existing"
    ref = f"r/ge/{image}@sha256:" + "a" * 64

    def inspect(requested: str) -> str:
        """Refuse any registry call beyond reading the requested release tag."""
        assert requested == tag
        return ref

    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda **_: None)
    monkeypatch.setattr(mod, "pushed_reference", inspect)
    monkeypatch.setitem(
        mod.IMAGES,
        image,
        replace(
            mod.IMAGES[image],
            stage=lambda _: pytest.fail("Deploy staged build inputs"),
        ),
    )
    monkeypatch.setattr(
        mod, "apt_fingerprint", lambda *_: pytest.fail("Deploy probed Debian packages")
    )
    monkeypatch.setattr(
        mod.subprocess, "call", lambda *_: pytest.fail("Deploy started a build")
    )
    args = [
        image,
        "--registry",
        "r/ge",
        "--image-version",
        "sha-existing",
        "--reuse",
        "--json",
    ]
    assert mod.main(args) == 0
    record = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert record["tag"] == tag
    assert record["ref"] == ref


def test_a_default_runtime_build_publishes_the_plugin_base_alias(
    monkeypatch,
) -> None:
    """A manual build without --image-version still publishes its short SHA tag."""
    mod = _load()
    monkeypatch.setattr(mod, "_refuse_if_dirty", lambda **_: None)
    monkeypatch.setattr(mod, "apt_fingerprint", lambda *_: "a" * 64)
    row = mod.IMAGES["runtime"]
    monkeypatch.setitem(mod.IMAGES, "runtime", replace(row, stage=lambda _: None))
    monkeypatch.setattr(mod, "control_plane_context", lambda *_: ("files", "runner"))
    calls: list[list[str]] = []

    def build(command: list[str]) -> int:
        """Capture both published tags and record the resulting digest."""
        calls.append(command)
        Path(command[command.index("--metadata-file") + 1]).write_text(
            json.dumps({"containerimage.digest": "sha256:" + "f" * 64})
        )
        return 0

    monkeypatch.setattr(mod.subprocess, "call", build)
    assert mod.main(["runtime", "--registry", "r/ge"]) == 0
    repo = "r/ge/runtime"
    short_commit = _git(mod.REPO_ROOT, "rev-parse", "HEAD").strip()[:12]
    assert f"{repo}:{short_commit}" in calls[0]
    assert any(arg.startswith(f"{repo}:content-") for arg in calls[0])


def test_the_debian_plan_rejects_changed_bytes_before_install(
    tmp_path: Path, monkeypatch
) -> None:
    """An existing content tag cannot name different installed package bytes."""
    apt = tmp_path / "apt-get"
    apt.write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  *--print-uris*) printf "%s\\n" "$APT_ROW";;\n'
        '  *install*) printf "%s\\n" "$@" > "$APT_INSTALL";;\n'
        "esac\n"
    )
    apt.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    marker = tmp_path / "install"
    cleanup = tmp_path / "cleanup"
    rm = tmp_path / "rm"
    rm.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$APT_CLEANUP"\n')
    rm.chmod(0o755)
    monkeypatch.setenv("APT_INSTALL", str(marker))
    monkeypatch.setenv("APT_CLEANUP", str(cleanup))
    plan = SCRIPTS / "hosted_image_apt.sh"
    args = ["sh", str(plan)]
    monkeypatch.setenv("APT_ROW", "'http://example.test/a' a.deb 17 SHA256:" + "a" * 64)
    fingerprint = subprocess.check_output(
        [*args, "fingerprint", "ca-certificates"], text=True
    ).strip()
    subprocess.run([*args, "install", fingerprint, "ca-certificates"], check=True)
    assert marker.read_text().splitlines() == [
        "-o",
        "Acquire::ForceHash=SHA256",
        "install",
        "--no-install-recommends",
        "-y",
        "ca-certificates",
    ]
    flags, *paths = cleanup.read_text().splitlines()
    assert (
        flags == "-rf"
        and paths
        and all(path.startswith("/var/lib/apt/lists/") for path in paths)
    )
    marker.unlink()
    cleanup.unlink()
    monkeypatch.setenv("APT_ROW", "'http://example.test/a' a.deb 17 SHA256:" + "b" * 64)
    refused = subprocess.run(
        [*args, "install", fingerprint, "ca-certificates"],
        capture_output=True,
        text=True,
    )
    assert refused.returncode == 1
    assert "package plan changed" in refused.stderr
    assert not marker.exists() and not cleanup.exists()


@pytest.mark.parametrize(
    ("image", "dockerfile", "resolved"),
    [
        ("control-plane", "FROM {base}", False),
        ("web", "ARG BASE={base}\nFROM ${BASE}", False),
        ("plugin-run", "ARG BASE\nFROM ${BASE}", True),
    ],
)
def test_debian_fingerprint_uses_the_exact_amd64_build_base(
    image: str, dockerfile: str, resolved: bool, tmp_path: Path, monkeypatch
) -> None:
    """The Docker probe uses the build base, requested packages, and installer bytes."""
    mod = _load()
    base = "r.example/ge/base@sha256:" + "c" * 64
    recipe = tmp_path / "Dockerfile"
    recipe.write_text(dockerfile.replace("{base}", base))
    row = replace(mod.IMAGES[image], dockerfile=recipe)
    program = b"#!/bin/sh\n# apt fingerprint fixture\n"
    output = [b"a" * 64 + b"\n"]
    calls = []

    def docker_run(command, **kwargs):
        """Record the Docker bridge invocation and return the probe response."""
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, output[0])

    monkeypatch.setattr(mod.subprocess, "run", docker_run)
    assert mod.apt_fingerprint(row, base if resolved else None, program) == "a" * 64
    ((command, kwargs),) = calls
    assert command == [
        "docker",
        "run",
        "--rm",
        "-i",
        "--platform",
        "linux/amd64",
        "--user",
        "0",
        "--entrypoint",
        "/bin/sh",
        base,
        "-s",
        "--",
        "fingerprint",
        *row.apt_packages,
    ]
    assert kwargs == {"input": program, "capture_output": True, "check": True}
    output[0] = b"missing-signed-package-index"
    with pytest.raises(ValueError, match="package fingerprint is unavailable"):
        mod.apt_fingerprint(row, base if resolved else None, program)


def test_an_apt_image_preview_and_fallback_use_the_commit_tag(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """The offline preview shows the commit version used on a fallback build."""
    mod = _load()
    repo = _zero_repo(tmp_path, monkeypatch, mod, ["20261020-r0"])
    for _ in range(2):
        head = _git(repo, "rev-parse", "HEAD").strip()
        assert mod.main(["web", "--registry", "r.example/p/ge", "--print"]) == 0
        assert json.loads(capsys.readouterr().out)["tag"].endswith(f":{head[:12]}")
        _commit(repo, "README.md", head)
    web = mod.build_command(
        mod.IMAGES["web"], "r/ge/web:sha-abc", "abc", tmp_path, push=True
    )
    assert "GE_CONTENT_VERSION=sha-abc" in web
