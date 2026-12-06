"""A `mcp` install pins pydantic in that pip command, no pin is older than main's,
and the demo's sources use the names of the mcp major it pins."""

import importlib.util
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]
# A pip command, up to the next `&&`, `;` or `|`, naming mcp or fastmcp as a package.
MCP_INSTALL = re.compile(
    r"\b(?:pip3?|uv pip)\s+install\b[^&;|\n]*(?<![\w./-])(?:fast)?mcp(?=[\s=<>~!\[]|$)"
)
# The version after `==`, to the next space or shell break, so `2.14.2-rc1` is whole.
VERSION = r"(\d[^\s;&|'\"]*)"
PYDANTIC_PIN = re.compile(rf"\bpydantic=={VERSION}")
# Dockerfile instructions are case-insensitive; a pip command ends at a shell break.
RUN_LINE = re.compile(r"\s*run\s", re.IGNORECASE)
COMMAND_BREAK = re.compile(r"&&|\|\||[;|]")
FLOOR_PACKAGES = ("pydantic", "mcp", "fastmcp")
# 2.14.2 fixes CVE-2026-133424 and CVE-2026-133429; 2.14.4 also takes jiter 0.19.0
# over 0.18.0, whose memory issues 2.14.2 and 2.14.3 carry.
RELEASE_FLOORS = {"pydantic": Version("2.14.4")}
DEMO_DOCKERFILE = "cli/example/demo-mcp/environment/Dockerfile"
DEMO_SERVER = "cli/example/demo-mcp/environment/server.py"
DEMO_SOLVE = "cli/example/demo-mcp/solution/solve.sh"
# The names that differ between mcp majors: the server's module, the result's error.
SDK_NAMES = {
    1: ("mcp.server.fastmcp", "isError"),
    2: ("mcp.server.mcpserver", "is_error"),
}
WORLD = re.compile(
    r"packages/plugins/benchmark-builder/evals/tasks/[^/]+/environment/world/Dockerfile"
)
FROZEN_WORLD = pytest.mark.xfail(
    strict=True,
    reason="F-bb-evals-pydantic-floor: bundle.toml's sidecar set is frozen below main",
)


def _mcp_installs(dockerfile_text: str) -> list[str]:
    """The pip commands, one per `&&`, `;` or `|` break in a RUN, that name `mcp`."""
    joined = dockerfile_text.replace("\\\n", " ")
    runs = [line for line in joined.splitlines() if RUN_LINE.match(line)]
    commands = [part for run in runs for part in COMMAND_BREAK.split(run)]
    return [command for command in commands if MCP_INSTALL.search(command)]


def _installs_mcp_unpinned(dockerfile_text: str) -> bool:
    """Whether a pip command installs `mcp` with no `pydantic==` pin in that command."""
    return any(not PYDANTIC_PIN.search(cmd) for cmd in _mcp_installs(dockerfile_text))


def _pins_below(dockerfile_text: str, floors: dict[str, Version]) -> list[str]:
    """The `package==version` pins in `mcp` pip commands older than their floor."""
    commands = _mcp_installs(dockerfile_text)
    pins = [
        (package, version)
        for package in floors
        for command in commands
        for version in re.findall(
            rf"\b{re.escape(package)}(?:\[[^\]]*\])?=={VERSION}", command
        )
    ]
    return [
        f"{package}=={version}"
        for package, version in pins
        if Version(version) < floors[package]
    ]


def _locked_version(lock_text: str, name: str) -> Version:
    """The version `uv.lock` records for the package called exactly `name`."""
    packages = tomllib.loads(lock_text)["package"]
    return Version(
        next(entry["version"] for entry in packages if entry["name"] == name)
    )


def _mcp_major(dockerfile_text: str) -> int:
    """The major version of the `mcp==` pin in the pip command that installs `mcp`."""
    pin = re.compile(r"(?<![\w./-])mcp(?:\[[^\]]*\])?==(\d+)")
    commands = _mcp_installs(dockerfile_text)
    return int(next(m for cmd in commands if (m := pin.search(cmd))).group(1))


def _sdk_drift(major: int, server_text: str, solve_text: str) -> list[str]:
    """The names of other mcp majors left in the demo, or this major's names missing."""
    drift = []
    for other, (module, field) in SDK_NAMES.items():
        if (module in server_text) != (other == major):
            drift.append(f"server.py: {module} for mcp {major}")
        if (field in solve_text) != (other == major):
            drift.append(f"solve.sh: {field} for mcp {major}")
    return drift


def _floors(lock_text: str) -> dict[str, Version]:
    """Each package's floor: its `uv.lock` version, or its fixed release when higher."""
    return {
        package: max(
            _locked_version(lock_text, package),
            RELEASE_FLOORS.get(package, Version("0")),
        )
        for package in FLOOR_PACKAGES
    }


def _dockerfile_names(root: Path) -> list[str]:
    """Repo-relative `Dockerfile` paths under root, skipping hidden dirs."""
    names = []
    for folder, dirs, filenames in os.walk(root):
        # Hidden dirs (git, worktrees, venvs, local data) and node_modules are skipped
        # so their copies stay out; a tracked file under one is not checked.
        dirs[:] = [
            name for name in dirs if not name.startswith(".") and name != "node_modules"
        ]
        for filename in filenames:
            path = Path(folder, filename)
            relative = path.relative_to(root).as_posix()
            if "Dockerfile" in relative and path.is_file():
                names.append(relative)
    return sorted(names)


def _mcp_dockerfiles() -> list[str]:
    """Dockerfiles under ROOT, repo-relative, with a pip command that installs `mcp`."""
    return [
        name
        for name in _dockerfile_names(ROOT)
        if _mcp_installs((ROOT / name).read_text())
    ]


def test_every_image_that_installs_mcp_pins_pydantic() -> None:
    """Unpinned, `mcp` takes the newest pydantic, which broke demo-mcp's oracle."""
    installing = _mcp_dockerfiles()
    assert installing, "the scan found no Dockerfile that installs mcp"
    # No list of good versions: a pin that breaks `mcp` fails the demo's oracle run.
    unpinned = [
        name for name in installing if _installs_mcp_unpinned((ROOT / name).read_text())
    ]
    assert unpinned == [], (
        f"these Dockerfiles install mcp without pydantic== in that command: {unpinned}"
    )


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Parametrize `dockerfile` over the mcp Dockerfiles, listed at collection."""
    if "dockerfile" in metafunc.fixturenames:
        metafunc.parametrize(
            "dockerfile",
            [
                pytest.param(name, marks=FROZEN_WORLD if WORLD.fullmatch(name) else ())
                for name in _mcp_dockerfiles()
            ],
        )


def test_no_pin_is_older_than_the_floor(dockerfile: str) -> None:
    """An image's pydantic, mcp and fastmcp pins are no older than main's (rule 4)."""
    floors = _floors((ROOT / "uv.lock").read_text())
    assert _pins_below((ROOT / dockerfile).read_text(), floors) == []


def test_the_demo_uses_the_sdk_names_of_the_mcp_it_pins() -> None:
    """Moving the pin without the server and solution broke the oracle on `isError`."""
    major = _mcp_major((ROOT / DEMO_DOCKERFILE).read_text())
    assert major in SDK_NAMES, f"add an SDK_NAMES row for mcp {major}"
    drift = _sdk_drift(
        major, (ROOT / DEMO_SERVER).read_text(), (ROOT / DEMO_SOLVE).read_text()
    )
    assert drift == []


@pytest.mark.parametrize(
    ("major", "server", "solve", "drifted"),
    [
        (2, "from mcp.server.mcpserver import MCPServer", "if r.is_error:", False),
        (1, "from mcp.server.fastmcp import FastMCP", "if r.isError:", False),
        (2, "from mcp.server.fastmcp import FastMCP", "if r.is_error:", True),
        (2, "from mcp.server.mcpserver import MCPServer", "if r.isError:", True),
        (1, "from mcp.server.mcpserver import MCPServer", "if r.isError:", True),
    ],
)
def test_the_sdk_drift_check_names_a_demo_left_on_another_major(
    major: int, server: str, solve: str, drifted: bool
) -> None:
    """A server or solution on the other major's names is drift, in either direction."""
    assert bool(_sdk_drift(major, server, solve)) is drifted


@pytest.mark.parametrize(
    ("run", "major"),
    [
        ("RUN pip install --no-cache-dir mcp==2.3.0 pydantic==2.14.2", 2),
        ("RUN pip install 'mcp[cli]==1.30.0' pydantic==2.14.2", 1),
        ("RUN pip install fastmcp==2.14.5 mcp==1.30.0", 1),
    ],
)
def test_the_mcp_major_is_read_from_the_mcp_pin_not_fastmcp(
    run: str, major: int
) -> None:
    """`fastmcp==2.14.5` does not stand in for the `mcp==` pin."""
    assert _mcp_major(run + "\n") == major


def test_the_matcher_flags_an_mcp_install_with_no_pydantic_pin() -> None:
    """The check reads a pin on a continued line and refuses a bare `mcp==` install."""
    bare = (
        "RUN python3 -m venv /opt/mcp \\\n"
        "    && /opt/mcp/bin/pip install --no-cache-dir mcp==1.13.1\n"
    )
    pinned = bare.rstrip("\n") + " pydantic==2.13.5\n"
    assert _installs_mcp_unpinned(bare)
    assert not _installs_mcp_unpinned(pinned)
    assert not _installs_mcp_unpinned(
        "RUN pip install --no-cache-dir requests==2.32.3\n"
    )


@pytest.mark.parametrize(
    ("run", "flagged"),
    [
        ("RUN pip install --no-cache-dir mcp==1.13.1", True),
        ("RUN pip3 install mcp==1.30.0", True),
        ("RUN uv pip install fastmcp==2.14.5", True),
        ("RUN python3 -m pip install 'mcp[cli]==1.13.1'", True),
        ("run pip install --no-cache-dir mcp==1.13.1", True),
        ("RUN pip install mcp==1.13.1 pydantic==2.13.5", False),
        ("RUN pip install requests==2.32.3 && mkdir /opt/mcp", False),
        ("RUN pip install -r /opt/mcp/requirements.txt", False),
    ],
)
def test_the_matcher_names_an_mcp_install_by_package(run: str, flagged: bool) -> None:
    """Only a pip command naming `mcp` or `fastmcp` as a package counts."""
    assert _installs_mcp_unpinned(run + "\n") is flagged


def test_a_pin_in_another_run_does_not_cover_the_mcp_install() -> None:
    """A pydantic pin for another venv's RUN leaves this venv's `mcp` unpinned."""
    apart = (
        "RUN /opt/a/bin/pip install pydantic==2.13.5\n"
        "RUN /opt/b/bin/pip install mcp==1.13.1\n"
    )
    assert _installs_mcp_unpinned(apart)


@pytest.mark.parametrize(
    ("pin", "below"),
    [
        ("2.13.5", True),
        ("2.9.0", True),
        ("2.14.0-rc1", True),
        ("2.14.0", False),
        ("2.15.1", False),
    ],
)
def test_a_pin_older_than_the_floor_is_named(pin: str, below: bool) -> None:
    """Versions compare as versions, so 2.9.0 is older than 2.14.0."""
    run = f"RUN pip install mcp==1.30.0 pydantic=={pin}\n"
    floors = {"pydantic": Version("2.14.0")}
    assert _pins_below(run, floors) == ([f"pydantic=={pin}"] if below else [])


def test_a_pin_for_another_venv_in_the_same_run_does_not_cover_mcp() -> None:
    """Another venv's pip pins its own resolver, so `mcp` here is still unpinned."""
    chained = (
        "RUN /opt/mcp/bin/pip install mcp==2.3.0"
        " && /opt/other/bin/pip install pydantic==2.14.4\n"
    )
    assert _installs_mcp_unpinned(chained)


def test_a_pin_outside_the_mcp_run_is_not_compared() -> None:
    """The floor is read where `mcp` is installed, not on another RUN's pydantic."""
    run = "RUN pip install pydantic==2.13.5\n"
    assert _pins_below(run, {"pydantic": Version("2.14.0")}) == []


@pytest.mark.parametrize(
    ("run", "named"),
    [
        ("RUN pip install mcp==1.30.0 pydantic==2.14.2", ["mcp==1.30.0"]),
        ("RUN pip install 'mcp[cli]==1.30.0' pydantic==2.14.2", ["mcp==1.30.0"]),
        ("RUN pip install fastmcp==2.14.5 mcp==2.3.0", ["fastmcp==2.14.5"]),
        ("RUN pip install mcp==2.3.0 pydantic==2.14.2", []),
    ],
)
def test_mcp_and_fastmcp_pins_are_held_to_their_own_floor(
    run: str, named: list[str]
) -> None:
    """Each package is compared to its own floor; `fastmcp==` never reads as `mcp==`."""
    floors = {
        "mcp": Version("2.3.0"),
        "fastmcp": Version("4.1.6"),
        "pydantic": Version("2.14.0"),
    }
    assert _pins_below(run + "\n", floors) == named


def test_the_locked_version_is_read_by_exact_package_name() -> None:
    """`pydantic-core` and `pydantic-settings` do not stand in for `pydantic`."""
    lock = (
        '[[package]]\nname = "pydantic-core"\nversion = "2.50.5"\n\n'
        '[[package]]\nname = "pydantic"\nversion = "2.14.0"\n\n'
        '[[package]]\nname = "pydantic-settings"\nversion = "2.15.0"\n'
    )
    assert _locked_version(lock, "pydantic") == Version("2.14.0")


def test_a_path_with_a_space_is_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk keeps a path whole, so a space in a directory name does not split it."""
    name = "odd dir/Dockerfile"
    (tmp_path / "odd dir").mkdir()
    (tmp_path / name).write_text("RUN pip install mcp==1.13.1\n")

    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    assert _mcp_dockerfiles() == [name]


def test_importing_the_module_starts_no_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Importing this module runs no process, so collecting it starts none."""

    def refuse(*args: object, **kwargs: object) -> None:
        """Fail the import if it starts a process."""
        raise AssertionError("a process started while the module was imported")

    monkeypatch.setattr(subprocess, "run", refuse)
    spec = importlib.util.spec_from_file_location("pins_import_check", __file__)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(importlib.util.module_from_spec(spec))


def test_nested_dockerfile_is_listed_but_hidden_and_node_modules_are_not(
    tmp_path: Path,
) -> None:
    """The walk keeps a nested Dockerfile and prunes hidden dirs and node_modules."""
    for folder in ("app", ".hidden", "node_modules"):
        (tmp_path / folder / "sub").mkdir(parents=True)
        (tmp_path / folder / "sub" / "Dockerfile").write_text("FROM scratch\n")
    assert _dockerfile_names(tmp_path) == ["app/sub/Dockerfile"]


def test_a_hidden_directory_is_not_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local data and virtualenvs in hidden directories stay out of the scan."""
    (tmp_path / ".ge-data").mkdir()
    (tmp_path / ".ge-data" / "Dockerfile").write_text("RUN pip install mcp==1.13.1\n")

    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    assert _mcp_dockerfiles() == []


def test_the_scan_finds_the_mcp_dockerfiles() -> None:
    """The walk finds the mcp Dockerfiles, so an empty scan cannot pass silently."""
    assert _mcp_dockerfiles()
