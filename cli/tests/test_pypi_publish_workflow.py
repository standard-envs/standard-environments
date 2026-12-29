"""Check the CLI release workflow's publishing configuration."""

import json
import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/pypi-publish.yml"


def _workflow() -> dict:
    """Read Actions configuration using its literal keys and values."""
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_every_release_waits_in_one_queue() -> None:
    """A tag and a merge never publish at once, and no waiting release is dropped."""
    assert _workflow()["concurrency"] == {
        "group": "pypi-publish-${{ github.event_name }}",
        "queue": "max",
        "cancel-in-progress": "false",
    }


def test_a_release_starts_from_main_or_a_cli_tag() -> None:
    """On main a change to either package starts a run, and no pull request does."""
    triggers = _workflow()["on"]
    assert set(triggers) == {"push", "workflow_dispatch"}
    paths = triggers["push"].pop("paths")
    assert triggers["push"] == {"tags": ["cli-v*"], "branches": ["main"]}
    root = WORKFLOW.parents[2]
    built = []
    for package in ("cli", "packages/ge-cli-core"):
        manifest = tomllib.loads((root / package / "pyproject.toml").read_text())
        sources = manifest["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"]
        built += [f"{package}/{name}" for name in ("pyproject.toml", *sources)]
    assert sorted(path.removesuffix("/**") for path in paths) == sorted(built)


def _git(repo: Path, *args: str) -> None:
    """Run git in a scratch repository, without the GIT_* variables a hook exports."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
    unsigned = ["-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
    subprocess.run(["git", *identity, *unsigned, *args], cwd=repo, env=env, check=True)


def _decide(
    tmp_path: Path,
    declared: tuple[str, str],
    published: tuple[str, str] | None,
    ref: str,
    tags: tuple[str, ...] = (),
    on_test: tuple[str, str] | None = None,
) -> str:
    """Run the workflow's decision on *ref* and return what it hands the publish jobs.
    Versions are core's, then the CLI's; *published* None is an index with no answer.
    TestPyPI holds *on_test*, or else what PyPI holds."""
    repo = tmp_path / "checkout"
    names = ("standardenvs-core", "standardenvs")
    manifests = ("packages/ge-cli-core/pyproject.toml", "cli/pyproject.toml")
    for manifest, version in zip(manifests, declared, strict=True):
        (repo / manifest).parent.mkdir(parents=True)
        (repo / manifest).write_text(
            f'[project]\nversion = "{version}"\n'
            f'dependencies = ["httpx==0.29.0", "standardenvs-core=={version}"]\n'
        )
    for index, held in (("live", published), ("test", on_test or published)):
        for name, versions in zip(names, held or (), strict=held is not None):
            answer = tmp_path / index / "pypi" / name / "json"
            answer.parent.mkdir(parents=True)
            # Every file is yanked: a yanked version still counts as published.
            releases = {version: [{"yanked": True}] for version in versions.split()}
            answer.write_text(json.dumps({"releases": releases}))
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", str(repo))
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c")
    for tag in tags:
        _git(repo, "tag", tag)
    uv = tmp_path / "bin/uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/sh\nif [ "$1" = run ]; then exec "{sys.executable}" -; fi\n')
    uv.chmod(0o755)
    steps = _workflow()["jobs"]["build"]["steps"]
    decide = next(step["run"] for step in steps if step.get("id") == "release")
    output = tmp_path / "output"
    output.touch()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {
        "PATH": f"{uv.parent}{os.pathsep}{env['PATH']}",
        "INDEXES": f"{tmp_path.as_uri()}/live {tmp_path.as_uri()}/test",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REF_TYPE": "branch" if ref == "main" else "tag",
        "GITHUB_REF_NAME": ref,
    }
    command = ["bash", "-e", "-c", decide]
    subprocess.run(
        command, cwd=repo, env=env, check=True, capture_output=True, text=True
    )
    return output.read_text()


def _built(tmp_path: Path) -> set[str]:
    """Every version the two manifests name when the build starts."""
    named = set()
    for manifest in ("packages/ge-cli-core/pyproject.toml", "cli/pyproject.toml"):
        project = tomllib.loads((tmp_path / "checkout" / manifest).read_text())[
            "project"
        ]
        other, core = project["dependencies"]
        assert other == "httpx==0.29.0"
        named |= {project["version"], core.removeprefix("standardenvs-core==")}
    return named


@pytest.mark.parametrize(
    ("declared", "published", "on_test", "tags", "version"),
    [
        (("0.2.5",) * 2, ("0.2.4 0.2.5",) * 2, None, (), "0.2.6"),
        (("0.2.5",) * 2, ("0.2.9 0.2.10",) * 2, None, (), "0.2.11"),
        (("0.3.0",) * 2, ("0.2.9",) * 2, None, ("cli-v0.2.1",), "0.3.0"),
        (("0.3.0", "0.2.5"), ("0.2.5",) * 2, None, (), "0.3.0"),
        (("0.2.5",) * 2, ("0.2.6", "0.2.5"), None, (), "0.2.7"),
        (("0.2.5",) * 2, ("0.2.5",) * 2, ("0.2.6", "0.2.5"), (), "0.2.7"),
        (("0.2.6",) * 2, ("0.2.5",) * 2, None, ("cli-v0.2.6",), "0.2.7"),
        (("0.2.5",) * 2, ("0.2.5",) * 2, None, ("cli-vnext",), "0.2.6"),
        (("0.2.5",) * 2, ("0.2.5",) * 2, None, ("cli-v0.3.0rc1",), "0.3.1"),
        (("0.2.6",) * 2, ("0.2.5 0.3.0rc1",) * 2, None, (), "0.3.1"),
    ],
    ids=[
        "next-patch",
        "compared-as-numbers",
        "raised-by-hand",
        "core-raised-alone",
        "half-on-pypi",
        "half-on-testpypi",
        "its-tag-exists",
        "a-tag-names-no-version",
        "a-prerelease-is-tagged",
        "past-a-pre-release",
    ],
)
def test_a_merge_always_publishes_a_version_no_index_or_tag_has(
    tmp_path: Path,
    declared: tuple[str, str],
    published: tuple[str, str],
    on_test: tuple[str, str] | None,
    tags: tuple[str, ...],
    version: str,
) -> None:
    """Both packages and the CLI's pin on core are built as the one free version."""
    decided = _decide(tmp_path, declared, published, "main", tags, on_test)
    assert decided == "publish=true\n"
    assert _built(tmp_path) == {version}


@pytest.mark.parametrize(
    ("published", "publish"), [("0.2.4", "true"), ("0.2.5", "false")]
)
def test_a_tag_publishes_only_its_own_new_version(
    tmp_path: Path, published: str, publish: str
) -> None:
    """A tag's run never picks another number, whatever the indexes hold."""
    tag = "cli-v0.2.5"
    decided = _decide(tmp_path, ("0.2.5",) * 2, (published,) * 2, tag, (tag,))
    assert decided == f"publish={publish}\n"
    assert _built(tmp_path) == {"0.2.5"}


@pytest.mark.parametrize(
    ("published", "ref", "reason"),
    [
        (None, "main", "urlopen error"),
        (("", ""), "main", "ValueError"),
        (("0.2.4",) * 2, "cli-v0.2.6", "expected tag cli-v0.2.5, got cli-v0.2.6"),
    ],
    ids=["index-does-not-answer", "index-lists-nothing", "tag-does-not-match"],
)
def test_a_push_that_cannot_be_judged_fails(
    tmp_path: Path, published: tuple[str, str] | None, ref: str, reason: str
) -> None:
    """The build fails and hands on no decision, so no publish job starts."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _decide(tmp_path, ("0.2.5",) * 2, published, ref)
    assert reason in refused.value.stderr
    assert (tmp_path / "output").read_text() == ""


def test_only_a_decided_release_reaches_an_index() -> None:
    """The first publish job needs the decision, and the others need that job."""
    jobs = _workflow()["jobs"]
    decision = "${{ steps.release.outputs.publish }}"
    assert jobs["build"]["outputs"] == {"publish": decision}
    assert jobs["publish-testpypi-core"]["if"] == (
        "github.event_name == 'push' && needs.build.outputs.publish == 'true'"
    )


def test_the_built_command_runs_before_its_files_are_kept() -> None:
    """Every publish job takes the kept files, so a broken command stops them all."""
    steps = _workflow()["jobs"]["build"]["steps"]
    order = [step.get("name", step.get("uses", "").partition("@")[0]) for step in steps]
    assert order[-3:] == [
        "Build both distributions",
        "Run the built command",
        "actions/upload-artifact",
    ]
    assert steps[-2]["run"].endswith(" se --help")


def test_cli_release_build_uses_no_shared_uv_cache() -> None:
    """The build runner's default cache setting cannot affect releases."""
    steps = _workflow()["jobs"]["build"]["steps"]
    setup_uv = next(
        step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@")
    )
    assert setup_uv["with"]["enable-cache"] == "false"


def test_both_cli_builds_require_hashes_for_the_shared_backend_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both build commands receive the shared constraints and hash mode."""
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\n')
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    steps = _workflow()["jobs"]["build"]["steps"]
    build = next(
        step["run"] for step in steps if step.get("name") == "Build both distributions"
    )
    output = subprocess.check_output(["bash", "-e", "-c", build], text=True)
    commands = [shlex.split(line) for line in output.splitlines()]
    for package, command in zip(
        ("standardenvs-core", "standardenvs"), commands, strict=True
    ):
        assert command[command.index("--package") + 1] == package
        assert command[command.index("--out-dir") + 1] == f"dist/{package}"
        assert "--require-build-hashes" in command
        constraint = command[command.index("--build-constraints") + 1]
        assert constraint == "images/batch-runner/build-backends/hatchling.txt"


@pytest.mark.parametrize(
    ("name", "needs", "environment", "package"),
    [
        ("publish-testpypi-core", "build", "testpypi", "standardenvs-core"),
        ("publish-testpypi", "publish-testpypi-core", "testpypi-cli", "standardenvs"),
        ("publish-pypi-core", "publish-testpypi", "pypi", "standardenvs-core"),
        ("publish-pypi", "publish-pypi-core", "pypi-cli", "standardenvs"),
    ],
)
def test_each_package_has_its_own_trusted_publisher(
    name: str, needs: str, environment: str, package: str
) -> None:
    """Both indexes publish core before the CLI and use distinct publishers."""
    job = _workflow()["jobs"][name]
    assert job["needs"] == needs
    assert "github.event_name == 'push'" in job["if"]
    assert "always()" not in job["if"]
    assert "refs/tags" not in job["if"]
    assert job["environment"] == environment
    assert job["env"]["PACKAGE"] == package
    download, publish = job["steps"]
    assert download["with"] == {"name": "cli-distributions", "path": "dist/"}
    assert publish["uses"].startswith("pypa/gh-action-pypi-publish@")
    assert publish["with"]["packages-dir"] == "dist/${{ env.PACKAGE }}/"
    if environment.startswith("testpypi"):
        assert publish["with"]["repository-url"] == "https://test.pypi.org/legacy/"
    else:
        assert "repository-url" not in publish["with"]
