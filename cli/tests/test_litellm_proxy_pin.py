"""The pinned LiteLLM proxy image is built from the sources and lock in this tree."""

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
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
    """Fail when the proxy image's sources or locked overlay packages changed."""
    # Review finding declined: no offline test can tie the recorded hash to the pushed
    # digest, as with the facade's pin (STA-376); the build prints both for a rebuild.
    recorded = RECORDED.findall(VARIABLES.read_text())
    assert recorded == [build.source_digest()], (
        "The LiteLLM proxy image's source differs from the pinned image's. On beast, "
        "run scripts/build_litellm_proxy_image.py from a clean checkout of this "
        "commit, then record the image digest and source sha256 it prints."
    )


def test_the_gateway_runs_the_proxy_image_not_the_plain_mirror() -> None:
    """`litellm_image` names our overlay, so a revert cannot bring back old packages."""
    match = IMAGE.search(VARIABLES.read_text())
    assert match and "/litellm-proxy@sha256:" in match[1], match and match[1]


#: Pure-Python overlay packages whose wheels need no per-test override.
PURE_OVERLAY = {"dnspython": "2.9.2", "filelock": "4.3.3", "oauthlib": "4.0.1"}


def _lock(
    fastapi_wheels: list[str] | None = None,
    pydantic_wheels: list[str] | None = None,
    core_wheels: list[str] | None = None,
    typing_inspection_wheels: list[str] | None = None,
    typing_extensions_wheels: list[str] | None = None,
) -> dict[str, Any]:
    """A lock holding the overlay packages with the given wheel file names."""
    if fastapi_wheels is None:
        fastapi_wheels = ["fastapi-0.163.2-py3-none-any.whl"]
    if pydantic_wheels is None:
        pydantic_wheels = ["pydantic-2.14.4-py3-none-any.whl"]
    if core_wheels is None:
        core_wheels = [
            "pydantic_core-2.50.5-cp312-cp312-manylinux_2_17_x86_64.whl",
            "pydantic_core-2.50.5-cp313-cp313-manylinux_2_17_x86_64.whl",
            "pydantic_core-2.50.5-cp313-cp313-macosx_11_0_arm64.whl",
        ]
    if typing_inspection_wheels is None:
        typing_inspection_wheels = ["typing_inspection-0.4.4-py3-none-any.whl"]
    if typing_extensions_wheels is None:
        typing_extensions_wheels = ["typing_extensions-4.16.0-py3-none-any.whl"]

    def _entry(name: str, version: str, wheels: list[str]) -> dict[str, Any]:
        """One `[[package]]` entry with indexed fake hashes."""
        return {
            "name": name,
            "version": version,
            "wheels": [
                {"url": f"https://files/{wheel}", "hash": f"sha256:{name}-{i}"}
                for i, wheel in enumerate(wheels)
            ],
        }

    return {
        "package": [
            {"name": "other", "version": "1.0.0", "wheels": []},
            _entry("fastapi", "0.163.2", fastapi_wheels),
            _entry("pydantic", "2.14.4", pydantic_wheels),
            _entry("pydantic-core", "2.50.5", core_wheels),
            _entry("typing-inspection", "0.4.4", typing_inspection_wheels),
            _entry("typing-extensions", "4.16.0", typing_extensions_wheels),
            *(
                _entry(name, version, [f"{name}-{version}-py3-none-any.whl"])
                for name, version in PURE_OVERLAY.items()
            ),
        ]
    }


def test_the_overlay_requirements_carry_universal_and_linux_x86_64_wheel_hashes() -> (
    None
):
    """Universal wheels get one hash; pydantic-core gets linux/x86_64 hashes."""
    assert build.overlay_requirements(_lock()) == (
        "fastapi==0.163.2 --hash=sha256:fastapi-0\n"
        "pydantic==2.14.4 --hash=sha256:pydantic-0\n"
        "pydantic-core==2.50.5 --hash=sha256:pydantic-core-0 "
        "--hash=sha256:pydantic-core-1\n"
        "typing-inspection==0.4.4 --hash=sha256:typing-inspection-0\n"
        "typing-extensions==4.16.0 --hash=sha256:typing-extensions-0\n"
        "dnspython==2.9.2 --hash=sha256:dnspython-0\n"
        "filelock==4.3.3 --hash=sha256:filelock-0\n"
        "oauthlib==4.0.1 --hash=sha256:oauthlib-0\n"
    )


def test_check_overlay_derives_targets_from_staged_requirements() -> None:
    """Overlay targets come from staged requirements.txt alone, not duplicated lists."""
    parsed = overlay.parse_requirements(build.overlay_requirements(_lock()))
    assert parsed == {
        "fastapi": "0.163.2",
        "pydantic": "2.14.4",
        "pydantic-core": "2.50.5",
        "typing-inspection": "0.4.4",
        "typing-extensions": "4.16.0",
        **PURE_OVERLAY,
    }
    assert not hasattr(overlay, "OVERLAY_ENV")
    dockerfile = (ROOT / build.DOCKERFILE).read_text()
    assert re.findall(r"^ARG\s+(\w+)", dockerfile, re.M) == [
        "LITELLM_VERSION",
        "GE_SOURCE_COMMIT",
    ]


@pytest.mark.parametrize("bad", ["", "\n", "fastapi>=0.163.2 --hash=sha256:0\n"])
def test_parse_requirements_refuses_empty_or_unpinned_lines(bad: str) -> None:
    """Malformed staged requirements fail the build instead of silently skipping."""
    with pytest.raises(ValueError):
        overlay.parse_requirements(bad)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fastapi_wheels": []},
        {"fastapi_wheels": ["fastapi-0.163.2-cp313-linux.whl"]},
        {"fastapi_wheels": ["a-py3-none-any.whl", "b-py3-none-any.whl"]},
        {"pydantic_wheels": []},
        {"core_wheels": []},
        {"core_wheels": ["pydantic_core-2.50.5-cp313-cp313-macosx_11_0_arm64.whl"]},
    ],
)
def test_the_overlay_requirements_refuse_missing_or_ambiguous_wheels(
    kwargs: dict[str, list[str]],
) -> None:
    """Missing target wheels or ambiguous universal wheels stop the build."""
    with pytest.raises(SystemExit) as refused:
        build.overlay_requirements(_lock(**kwargs))
    assert refused.value.code not in (0, None)


WANT_OVERLAY = {
    "fastapi": "0.163.2",
    "pydantic": "2.14.4",
    "pydantic-core": "2.50.5",
    "typing-inspection": "0.4.4",
    "typing-extensions": "4.16.0",
}
OLDER_BASE = {
    "fastapi": "0.136.3",
    "pydantic": "2.13.4",
    "pydantic-core": "2.46.4",
    "typing-inspection": "0.4.2",
    "typing-extensions": "4.15.0",
}


@pytest.mark.parametrize(
    ("litellm", "installed", "problem"),
    [
        ("1.109.0", OLDER_BASE, None),
        ("1.109.0", {**OLDER_BASE, "fastapi": "0.163.2"}, None),
        ("1.110.0", OLDER_BASE, "litellm 1.110.0"),
        ("1.109.0", WANT_OVERLAY, "plain mirror"),
        (
            "1.109.0",
            {**OLDER_BASE, "fastapi": "0.170.0"},
            "the base ships fastapi 0.170.0, "
            "newer than lock 0.163.2: refusing to downgrade",
        ),
        (
            "1.109.0",
            {**OLDER_BASE, "pydantic": "2.15.0"},
            "the base ships pydantic 2.15.0, "
            "newer than lock 2.14.4: refusing to downgrade",
        ),
        (
            "1.109.0",
            {**OLDER_BASE, "pydantic-core": "2.51.0"},
            "the base ships pydantic-core 2.51.0, "
            "newer than lock 2.50.5: refusing to downgrade",
        ),
        (
            "1.109.0",
            {**OLDER_BASE, "typing-inspection": "0.5.0"},
            "the base ships typing-inspection 0.5.0, "
            "newer than lock 0.4.4: refusing to downgrade",
        ),
        (
            "1.109.0",
            {**OLDER_BASE, "typing-extensions": "4.17.0"},
            "the base ships typing-extensions 4.17.0, "
            "newer than lock 4.16.0: refusing to downgrade",
        ),
    ],
)
def test_the_base_must_be_the_pinned_litellm_and_need_non_downgrading_overlay(
    litellm: str, installed: dict[str, str], problem: str | None
) -> None:
    """A base off the pin, already current, or newer than the lock stops the build."""
    found = overlay.base_problem(litellm, installed, "1.109.0", WANT_OVERLAY)
    assert (found is None) if problem is None else (problem in (found or ""))


@pytest.mark.parametrize(
    ("package", "entries", "meta", "module", "want", "problem"),
    [
        (
            "fastapi",
            ["fastapi-0.163.2.dist-info", "fastapi_cli-0.1.dist-info"],
            "0.163.2",
            "0.163.2",
            "0.163.2",
            None,
        ),
        (
            "pydantic",
            [
                "pydantic-2.14.4.dist-info",
                "pydantic_core-2.50.5.dist-info",
                "pydantic_settings-2.15.0.dist-info",
            ],
            "2.14.4",
            "2.14.4",
            "2.14.4",
            None,
        ),
        (
            "pydantic-core",
            ["pydantic_core-2.50.5.dist-info", "pydantic-2.14.4.dist-info"],
            "2.50.5",
            "2.50.5",
            "2.50.5",
            None,
        ),
        (
            "pydantic-core",
            ["pydantic_core-2.50.5.dist-info", "pydantic_core-2.46.4.dist-info"],
            "2.50.5",
            "2.50.5",
            "2.50.5",
            "exactly",
        ),
        (
            "fastapi",
            ["fastapi-0.136.3.dist-info"],
            "0.136.3",
            "0.136.3",
            "0.163.2",
            "exactly",
        ),
        (
            "pydantic",
            ["pydantic-2.14.4.dist-info"],
            "2.13.4",
            "2.14.4",
            "2.14.4",
            "importlib.metadata",
        ),
        (
            "typing-inspection",
            ["typing_inspection-0.4.4.dist-info"],
            "0.4.4",
            None,
            "0.4.4",
            None,
        ),
        (
            "pydantic-core",
            ["pydantic_core-2.50.5.dist-info"],
            "2.50.5",
            "2.46.4",
            "2.50.5",
            "module is",
        ),
    ],
)
def test_the_swap_leaves_one_dist_info_at_the_locked_version(
    package: str,
    entries: list[str],
    meta: str,
    module: str | None,
    want: str,
    problem: str | None,
) -> None:
    """A leftover old dist-info or a half-replaced package fails the image build."""
    found = overlay.swap_problem(package, entries, meta, module, want)
    assert (found is None) if problem is None else (problem in (found or ""))


@pytest.mark.parametrize(
    ("package", "module"),
    [("dnspython", "dns"), ("pydantic-core", "pydantic_core"), ("fastapi", "fastapi")],
)
def test_the_swap_imports_a_package_by_its_module_name(
    package: str, module: str
) -> None:
    """dnspython installs `dns`, so its distribution name cannot be imported."""
    assert overlay.module_name(package) == module


def test_a_package_without_python_files_keeps_its_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The import error then names the package, where a bare StopIteration would not."""
    monkeypatch.setattr(overlay.metadata, "files", lambda _: [Path("ext/_c.so")])
    assert overlay.module_name("compiled") == "compiled"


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


def test_check_after_verifies_requires_dist_for_every_overlaid_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_check_after` checks retained base deps across every overlay package."""
    want = overlay.parse_requirements(build.overlay_requirements(_lock()))
    requires_map = {
        "fastapi": ["starlette>=0.46.0", "anyio>=4.1.0"],
        "pydantic": [
            "annotated-types>=0.6.0",
            "pydantic-core==2.50.5",
            "typing-extensions>=4.14.1",
            "typing-inspection>=0.4.2",
        ],
        "pydantic-core": ["typing-extensions>=4.14.1"],
        "typing-inspection": ["typing-extensions>=4.12.0"],
        "typing-extensions": [],
        **{name: [] for name in PURE_OVERLAY},
    }
    checked: list[str] = []

    class _Dist:
        """Minimal distribution stub for `importlib.metadata.distributions`."""

        def __init__(self, name: str, version: str) -> None:
            """Store distribution name and installed version."""
            self.metadata = {"Name": name}
            self.version = version

    def fake_requires(name: str) -> list[str]:
        """Record which overlaid package was checked and return its requirements."""
        checked.append(name)
        return requires_map[name]

    base = {
        **want,
        "starlette": "1.3.1",
        "anyio": "4.9.0",
        "annotated-types": "0.5.0",
    }
    monkeypatch.setattr(
        overlay.metadata,
        "distributions",
        lambda: [_Dist(name, ver) for name, ver in base.items()],
    )
    monkeypatch.setattr(overlay.metadata, "requires", fake_requires)

    problem = overlay._check_after(want)
    assert problem is not None and "annotated-types 0.5.0" in problem
    assert checked == list(want)

    checked.clear()
    base["annotated-types"] = "0.7.0"
    site_entries = [
        f"{name.replace('-', '_')}-{ver}.dist-info" for name, ver in want.items()
    ]
    monkeypatch.setattr(overlay, "_site_entries", lambda: site_entries)
    monkeypatch.setattr(overlay.metadata, "version", lambda name: want[name])
    monkeypatch.setattr(
        overlay,
        "_module_version",
        lambda name: (
            want[name] if name in ("fastapi", "pydantic", "pydantic-core") else None
        ),
    )
    openapi_calls: list[bool] = []

    def fake_openapi() -> dict[str, dict[str, object]]:
        """Record the proxy OpenAPI check and return one synthetic path."""
        openapi_calls.append(True)
        return {"paths": {"/health": {}}}

    fake_proxy = SimpleNamespace(app=SimpleNamespace(openapi=fake_openapi))
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "litellm.proxy", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", fake_proxy)

    assert overlay._check_after(want) is None
    assert checked == list(want)
    assert openapi_calls == [True]

    base["orjson"] = "3.13.0"
    problem = overlay._check_after(want)
    assert problem is not None and "orjson 3.13.0" in problem


def test_a_release_candidate_base_is_compared_not_crashed_on() -> None:
    """A pre-release version is a normal comparison, not a traceback in the build."""
    installed = {
        "fastapi": "0.164.0rc1",
        "pydantic": "2.15.0rc1",
        "pydantic-core": "2.51.0rc1",
        "typing-inspection": "0.4.5rc1",
        "typing-extensions": "4.17.0rc1",
    }
    found = overlay.base_problem("1.109.0", installed, "1.109.0", WANT_OVERLAY)
    assert "plain mirror" in (found or "")


def _checkout(monkeypatch: pytest.MonkeyPatch, status: str) -> list[list[str]]:
    """Fake git with *status* as `git status --porcelain`; return the docker calls."""
    docker: list[list[str]] = []

    def git(*args: str) -> str:
        """`status` gives *status*, `rev-parse` a commit, `ls-files` the image files."""
        files = "\n".join((build.DOCKERFILE, build.CHECKS, build.STAND_IN))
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
    (image / "orjson_stand_in.py").write_bytes(b"")
    _checkout(monkeypatch, "")
    monkeypatch.setattr(build, "REPO_ROOT", tmp_path)
    built: list[bytes] = []
    staged_reqs: list[str] = []

    def call(command: list[str]) -> int:
        """Edit the live Dockerfile mid-build, then read what the build would read."""
        (image / "Dockerfile").write_bytes(b"FROM edited\n")
        built.append(Path(command[command.index("--file") + 1]).read_bytes())
        staged_reqs.append(
            (Path(command[-1]) / "stage" / "requirements.txt").read_text()
        )
        return 0

    monkeypatch.setattr(build.subprocess, "call", call)
    monkeypatch.setattr(build, "_pushed_ref", lambda metadata, tag: tag)
    assert build.main([]) == 0
    assert built == [b"FROM scratch\n"]
    expected_reqs, _ = build.build_inputs()
    assert staged_reqs == [expected_reqs]
    assert set(overlay.parse_requirements(staged_reqs[0])) == {
        name for name, _ in build.OVERLAY_SPECS
    }
    assert build.source_digest() not in capsys.readouterr().out


@pytest.mark.parametrize(
    "body", [b'{"a":', b"NaN", b'"\\ud800"', b"\xff", b"", b"{}x", None]
)
def test_the_orjson_stand_in_refuses_bodies_orjson_refuses(body: Any) -> None:
    """LiteLLM answers 400 on this error, and repairs lone surrogates after it."""
    stand_in = _load(build.STAND_IN)
    with pytest.raises(json.JSONDecodeError) as refused:
        stand_in.loads(body)
    assert refused.type is stand_in.JSONDecodeError


def test_the_orjson_stand_in_shares_no_key_between_bodies() -> None:
    """A key cache reused across requests is what GHSA-8w9h-qcf8-jg86 poisons."""
    stand_in = _load(build.STAND_IN)
    first, second = (stand_in.loads(b'{"model": "m"}') for _ in range(2))
    assert first == second == {"model": "m"}
    assert next(iter(first)) is not next(iter(second))


def test_the_orjson_stand_in_serializes_as_litellm_expects() -> None:
    """Compact UTF-8, null for NaN, `default` for unknown types, else TypeError."""
    stand_in = _load(build.STAND_IN)
    options = stand_in.OPT_NON_STR_KEYS | stand_in.OPT_SERIALIZE_NUMPY
    body = {1: [float("nan"), "\u00e9", (1, 2.0)]}
    assert (
        stand_in.dumps(body, option=options) == '{"1":[null,"\u00e9",[1,2.0]]}'.encode()
    )
    assert stand_in.dumps([object()], default=lambda _: "x") == b'["x"]'
    for unknown in (object(), "\ud800"):
        with pytest.raises(TypeError):
            stand_in.dumps(unknown)
