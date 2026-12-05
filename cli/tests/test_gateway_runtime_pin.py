"""The pinned gateway facade image is built from the facade source in this tree."""

import importlib.util
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
VARIABLES = ROOT / "infra/litellm/gcp/variables.tf"
RECORDED = re.compile(r"^# Built from facade source sha256:([0-9a-f]{64})", re.M)


def _build_script():
    """Load `scripts/build_gateway_runtime_image.py`, which is not a package module."""
    path = ROOT / "scripts/build_gateway_runtime_image.py"
    spec = importlib.util.spec_from_file_location("build_gateway_runtime_image", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_pinned_facade_image_matches_the_facade_source() -> None:
    """Fail when the facade changed since `runtime_proxy_image`'s image was built."""
    recorded = RECORDED.findall(VARIABLES.read_text())
    # Review 2026-11-10: the digest runs `uv export`, so a uv release that changed its
    # output would ask for a re-record; that text is the image's requirements.txt, and
    # the Mac and beast both run uv 0.13.5.
    current = _build_script().source_digest()
    assert recorded == [current], (
        "The gateway facade's source differs from the pinned image's. On beast, "
        "run scripts/build_gateway_runtime_image.py from a clean checkout of this "
        "commit, then record the image digest and facade source sha256 it prints."
    )


def test_every_workspace_package_the_facade_installs_counts_as_its_source() -> None:
    """A workspace package added to the facade's export joins the digest unasked."""
    export = (
        "-e ./packages/ge-cloud-run-identity\n"
        "-e ./packages/ge-telemetry\n"
        "-e ./services/gateway-runtime\n"
        "annotated-doc==0.0.5\n"
        "annotated-types==0.8.0\n"
    )
    assert _build_script().workspace_sources(export) == [
        "packages/ge-cloud-run-identity/src",
        "packages/ge-cloud-run-identity/pyproject.toml",
        "packages/ge-telemetry/src",
        "packages/ge-telemetry/pyproject.toml",
        "services/gateway-runtime/src",
        "services/gateway-runtime/pyproject.toml",
    ]


FACADE_MAIN = "services/gateway-runtime/src/ge_gateway_runtime/main.py"
IDENTITY_INIT = "packages/ge-cloud-run-identity/src/ge_cloud_run_identity/__init__.py"
DOCKERFILE = "images/gateway-runtime/Dockerfile"
TRACKED = {
    DOCKERFILE: b"FROM scratch\n",
    "packages/ge-cloud-run-identity/pyproject.toml": b"[project]\nname='identity'\n",
    IDENTITY_INIT: b"IDENTITY = 1\n",
    "services/gateway-runtime/pyproject.toml": b"[project]\nname='facade'\n",
    FACADE_MAIN: b"FACADE = 1\n",
}
EXPORT = (
    "-e ./packages/ge-cloud-run-identity\n-e ./services/gateway-runtime\nfastapi==1\n"
)


def _checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: str
) -> SimpleNamespace:
    """The build script on the tracked tree in *tmp_path*, git saying *status*; it
    records what it builds, and runs the result's `edit` before each build step."""
    for name, content in TRACKED.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(content)
    seen = SimpleNamespace(
        build=_build_script(),
        docker=[],
        dockerfiles=[],
        wheels=[],
        untracked=[],
        edit=lambda: None,
    )

    def git(*args: str) -> str:
        """`status` gives *status*, `rev-parse` a commit, `ls-files` the tracked files
        under the given paths, and the untracked ones when asked for `--others`."""
        if args[2] == "ls-files":
            paths = args[args.index("--") + 1 :]
            names = [*TRACKED, *(seen.untracked if "--others" in args else [])]
            return "\n".join(
                name
                for name in names
                if any(name == p or name.startswith(p + "/") for p in paths)
            )
        return {"status": status, "rev-parse": "c0ffee" * 7}[args[2]]

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """`uv export` gives the export; `uv build` reads its tree, drops a wheel."""
        if command[1] == "export":
            exported = "fastapi==1\n" if "--no-emit-package" in command else EXPORT
            return subprocess.CompletedProcess(command, 0, stdout=exported)
        seen.edit()
        source = Path(str(kwargs["cwd"]))
        seen.wheels.append([path.read_bytes() for path in sorted(source.rglob("*.py"))])
        identity = "ge-cloud-run-identity" in [*command, source.name]
        wheel = (
            "ge_cloud_run_identity" if identity else "ge_gateway_runtime"
        ) + "-0.1.0"
        out = Path(command[command.index("--out-dir") + 1])
        (out / f"{wheel}-py3-none-any.whl").touch()
        return subprocess.CompletedProcess(command, 0)

    def call(command: list[str]) -> int:
        """Record the docker command and the Dockerfile it names."""
        seen.edit()
        seen.docker.append(command)
        seen.dockerfiles.append(Path(command[command.index("--file") + 1]).read_bytes())
        return 0

    monkeypatch.setattr(seen.build, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(seen.build, "_git", git)
    monkeypatch.setattr(seen.build, "subprocess", SimpleNamespace(run=run, call=call))
    monkeypatch.setattr(seen.build, "_pushed_ref", lambda metadata, tag: tag)
    return seen


@pytest.mark.parametrize("argv", [[], ["--allow-dirty"]])
def test_a_dirty_checkout_is_never_pushed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str]
) -> None:
    """The tag and label name HEAD, so a dirty tree builds only with `--no-push`."""
    seen = _checkout(monkeypatch, tmp_path, f" M {DOCKERFILE}")
    # Review finding declined: both refusals stop the build the same way, so this pins
    # that nothing is built and the exit fails, not which message is printed.
    with pytest.raises(SystemExit) as refused:
        seen.build.main(argv)
    assert refused.value.code not in (0, None)
    assert seen.docker == [] and seen.wheels == []


def test_a_dirty_checkout_builds_locally_with_allow_dirty_and_no_push(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A local test build from a dirty tree loads the image and pushes nothing."""
    seen = _checkout(monkeypatch, tmp_path, f" M {DOCKERFILE}")
    assert seen.build.main(["--allow-dirty", "--no-push"]) == 0
    assert "--load" in seen.docker[0] and "--push" not in seen.docker[0]


def test_a_dirty_local_build_takes_the_working_tree_as_it_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A new untracked module is built in, and a file deleted locally is left out."""
    seen = _checkout(monkeypatch, tmp_path, f" M {FACADE_MAIN}")
    added = "services/gateway-runtime/src/ge_gateway_runtime/added.py"
    (tmp_path / added).write_bytes(b"ADDED = 1\n")
    seen.untracked.append(added)
    (tmp_path / IDENTITY_INIT).unlink()
    assert seen.build.main(["--allow-dirty", "--no-push"]) == 0
    assert sorted(seen.wheels) == [[], [b"ADDED = 1\n", TRACKED[FACADE_MAIN]]]


def test_a_clean_checkout_pushes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A clean tree is what a pinned image is built from, so it is pushed."""
    seen = _checkout(monkeypatch, tmp_path, "")
    assert seen.build.main([]) == 0
    assert "--push" in seen.docker[0] and "--load" not in seen.docker[0]


def test_an_edit_during_the_build_cannot_reach_the_image_or_its_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The wheels, the Dockerfile and the printed digest all come from one snapshot."""
    seen = _checkout(monkeypatch, tmp_path, "")
    recorded = seen.build.source_digest()

    def edit() -> None:
        """Change the live facade, identity package and Dockerfile mid-build."""
        for name in (FACADE_MAIN, IDENTITY_INIT, DOCKERFILE):
            (tmp_path / name).write_bytes(b"EDITED\n")

    seen.edit = edit
    assert seen.build.main([]) == 0
    assert sorted(seen.wheels) == [[TRACKED[FACADE_MAIN]], [TRACKED[IDENTITY_INIT]]]
    assert seen.dockerfiles == [TRACKED[DOCKERFILE]]
    assert seen.build.source_digest() != recorded
    assert f"facade source sha256:{recorded}" in capsys.readouterr().out
