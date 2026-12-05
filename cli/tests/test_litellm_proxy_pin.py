"""The pinned LiteLLM proxy image is built from the sources and lock in this tree."""

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
VARIABLES = ROOT / "infra/litellm/gcp/variables.tf"
RECORDED = re.compile(r"^# Built from litellm proxy source sha256:([0-9a-f]{64})", re.M)
IMAGE = re.compile(r'variable "litellm_image".*?default\s*=\s*"([^"]+)"', re.S)


def _load(relative: str) -> ModuleType:
    """Load a script that is not a package module, by path."""
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build = _load("scripts/build_litellm_proxy_image.py")
overlay = _load("images/litellm-proxy/check_overlay.py")


def test_the_pinned_proxy_image_matches_its_source() -> None:
    """Fail when the proxy image's sources or locked FastAPI changed after its build."""
    # Review finding declined: no offline test can tie the recorded hash to the pushed
    # digest, as with the facade's pin (STA-376); the build prints both for a rebuild.
    recorded = RECORDED.findall(VARIABLES.read_text())
    assert recorded == [build.source_digest()], (
        "The LiteLLM proxy image's source differs from the pinned image's. On beast, "
        "run scripts/build_litellm_proxy_image.py from a clean checkout of this "
        "commit, then record the image digest and source sha256 it prints."
    )


def test_the_gateway_runs_the_proxy_image_not_the_plain_mirror() -> None:
    """`litellm_image` names our overlay, so a revert cannot bring back old FastAPI."""
    match = IMAGE.search(VARIABLES.read_text())
    assert match and "/litellm-proxy@sha256:" in match[1], match and match[1]


def _lock(wheels: list[str]) -> dict[str, Any]:
    """A lock holding FastAPI with the given wheel file names."""
    return {
        "package": [
            {"name": "other", "version": "1.0.0", "wheels": []},
            {
                "name": "fastapi",
                "version": "0.163.2",
                "wheels": [
                    {"url": f"https://files/{name}", "hash": f"sha256:{i}"}
                    for i, name in enumerate(wheels)
                ],
            },
        ]
    }


def test_the_requirement_carries_the_universal_wheels_hash() -> None:
    """pip verifies the one wheel the lock hashes; an sdist hash would not match it."""
    lock = _lock(["fastapi-0.163.2-py3-none-any.whl"])
    assert build.fastapi_requirement(lock) == "fastapi==0.163.2 --hash=sha256:0\n"


@pytest.mark.parametrize(
    "wheels",
    [
        [],
        ["fastapi-0.163.2-cp313-linux.whl"],
        ["a-py3-none-any.whl", "b-py3-none-any.whl"],
    ],
)
def test_the_requirement_refuses_a_lock_without_exactly_one_universal_wheel(
    wheels: list[str],
) -> None:
    """No wheel, or two, leaves no single hash to hold the install to."""
    # Review finding declined: the test above passes the same `_lock` through
    # `locked_package`, so these locks reach the wheel rule.
    with pytest.raises(SystemExit) as refused:
        build.fastapi_requirement(_lock(wheels))
    assert refused.value.code not in (0, None)


@pytest.mark.parametrize(
    ("litellm", "fastapi", "problem"),
    [
        ("1.109.0", "0.136.3", None),
        ("1.110.0", "0.136.3", "litellm 1.110.0"),
        ("1.109.0", "0.163.2", "plain mirror"),
        ("1.109.0", "0.170.0", "plain mirror"),
    ],
)
def test_the_base_must_be_the_pinned_litellm_with_an_older_fastapi(
    litellm: str, fastapi: str, problem: str | None
) -> None:
    """A bump the base already covers, or a base off the pin, stops the build."""
    found = overlay.base_problem(litellm, fastapi, "1.109.0", "0.163.2")
    assert (found is None) if problem is None else (problem in (found or ""))


@pytest.mark.parametrize(
    ("entries", "meta", "module", "problem"),
    [
        (
            ["fastapi-0.163.2.dist-info", "fastapi_cli-0.1.dist-info"],
            "0.163.2",
            "0.163.2",
            None,
        ),
        (
            ["fastapi-0.163.2.dist-info", "fastapi-0.136.3.dist-info"],
            "0.163.2",
            "0.163.2",
            "exactly",
        ),
        (["fastapi-0.136.3.dist-info"], "0.136.3", "0.136.3", "exactly"),
        (["fastapi-0.163.2.dist-info"], "0.136.3", "0.163.2", "importlib.metadata"),
        (["fastapi-0.163.2.dist-info"], "0.163.2", "0.136.3", "module is"),
    ],
)
def test_the_swap_leaves_one_fastapi_at_the_locked_version(
    entries: list[str], meta: str, module: str, problem: str | None
) -> None:
    """A leftover old dist-info or a half-replaced package fails the image build."""
    found = overlay.swap_problem(entries, meta, module, "0.163.2")
    assert (found is None) if problem is None else (problem in (found or ""))


FASTAPI_REQUIRES = [
    "starlette>=0.46.0",
    "anyio>=4.1.0",
    "typing-inspection>=0.4.2",
    "opentelemetry-sdk>=1.44.0; extra == 'standard'",
    "tomli>=2; python_version < '3.8'",
]
MET = {"starlette": "1.3.1", "anyio": "4.9.0", "typing-inspection": "0.4.2"}


@pytest.mark.parametrize(
    ("versions", "problem"),
    [
        (MET, None),
        ({**MET, "starlette": "0.45.3"}, "starlette 0.45.3"),
        (
            {"starlette": "1.3.1", "typing-inspection": "0.4.2"},
            "anyio is not installed",
        ),
    ],
)
def test_the_swap_checks_fastapis_own_requirements_against_the_base(
    versions: dict[str, str], problem: str | None
) -> None:
    """`--no-deps` leaves the base's starlette and anyio, so the build checks them."""
    found = overlay.requirement_problems(FASTAPI_REQUIRES, versions)
    assert (not found) if problem is None else any(problem in line for line in found)


def test_a_release_candidate_base_is_compared_not_crashed_on() -> None:
    """A pre-release version is a normal comparison, not a traceback in the build."""
    found = overlay.base_problem("1.109.0", "0.164.0rc1", "1.109.0", "0.163.2")
    assert "plain mirror" in (found or "")


def _checkout(monkeypatch: pytest.MonkeyPatch, status: str) -> list[list[str]]:
    """Fake git with *status* as `git status --porcelain`; return the docker calls."""
    docker: list[list[str]] = []

    def git(*args: str) -> str:
        """`status` gives *status*, `rev-parse` a commit, `ls-files` the image files."""
        files = f"{build.IMAGE_DIR}/Dockerfile\n{build.IMAGE_DIR}/check_overlay.py"
        return {"status": status, "rev-parse": "c0ffee" * 7, "ls-files": files}.get(
            args[2], ""
        )

    def call(command: list[str]) -> int:
        """Record the docker command and report success."""
        docker.append(command)
        return 0

    monkeypatch.setattr(build, "_git", git)
    monkeypatch.setattr(build.subprocess, "call", call)
    return docker


@pytest.mark.parametrize("argv", [[], ["--allow-dirty"]])
def test_a_dirty_checkout_is_never_pushed(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    """The tag and label name HEAD, so a dirty tree builds only with `--no-push`."""
    docker = _checkout(monkeypatch, " M images/litellm-proxy/Dockerfile")
    with pytest.raises(SystemExit) as refused:
        build.main(argv)
    assert refused.value.code not in (0, None)
    assert docker == []


def test_a_dirty_checkout_builds_locally_with_allow_dirty_and_no_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local test build from a dirty tree loads the image and pushes nothing."""
    docker = _checkout(monkeypatch, " M images/litellm-proxy/Dockerfile")
    assert build.main(["--allow-dirty", "--no-push"]) == 0
    assert "--load" in docker[0] and "--push" not in docker[0]


def test_a_clean_checkout_pushes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clean tree is what a pinned image is built from, so it is pushed."""
    docker = _checkout(monkeypatch, "")
    monkeypatch.setattr(build, "_pushed_ref", lambda metadata, tag: tag)
    assert build.main([]) == 0
    assert "--push" in docker[0] and "--load" not in docker[0]


def test_an_edit_during_the_build_cannot_reach_the_image_or_its_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The build reads a snapshot, so the printed digest names what was built."""
    image = tmp_path / build.IMAGE_DIR
    image.mkdir(parents=True)
    (image / "Dockerfile").write_bytes(b"FROM scratch\n")
    (image / "check_overlay.py").write_bytes(b"print('checks')\n")
    _checkout(monkeypatch, "")
    monkeypatch.setattr(build, "REPO_ROOT", tmp_path)
    built: list[bytes] = []

    def call(command: list[str]) -> int:
        """Edit the live Dockerfile mid-build, then read what the build would read."""
        (image / "Dockerfile").write_bytes(b"FROM edited\n")
        built.append(Path(command[command.index("--file") + 1]).read_bytes())
        return 0

    monkeypatch.setattr(build.subprocess, "call", call)
    monkeypatch.setattr(build, "_pushed_ref", lambda metadata, tag: tag)
    assert build.main([]) == 0
    assert built == [b"FROM scratch\n"]
    assert build.source_digest() not in capsys.readouterr().out
