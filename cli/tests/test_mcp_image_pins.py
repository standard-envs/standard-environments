"""An image that installs `mcp` pins pydantic in that RUN, no older than main's."""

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
PYDANTIC_PIN = re.compile(r"\bpydantic==(\d[\w.]*)")
# CVE-2026-133424 and CVE-2026-133429 (GHSA-3r8g-cqwr-jr29, GHSA-qpmf-fgh3-ff25) hit
# pydantic 2.14.0 and 2.14.1; 2.14.2 fixes both.
PYDANTIC_ADVISORY_FLOOR = Version("2.14.2")
WORLD = re.compile(
    r"packages/plugins/benchmark-builder/evals/tasks/[^/]+/environment/world/Dockerfile"
)
FROZEN_WORLD = pytest.mark.xfail(
    strict=True,
    reason="F-bb-evals-pydantic-floor: bundle.toml's sidecar set is frozen at 2.13.4",
)


def _mcp_runs(dockerfile_text: str) -> list[str]:
    """The RUN instructions, continuations joined, whose pip command names `mcp`."""
    joined = dockerfile_text.replace("\\\n", " ")
    runs = [line for line in joined.splitlines() if line.lstrip().startswith("RUN ")]
    return [run for run in runs if MCP_INSTALL.search(run)]


def _installs_mcp_unpinned(dockerfile_text: str) -> bool:
    """Whether a RUN installs `mcp` without a `pydantic==` pin in that same RUN."""
    return any(not PYDANTIC_PIN.search(run) for run in _mcp_runs(dockerfile_text))


def _pins_below(dockerfile_text: str, floor: Version) -> list[str]:
    """The `pydantic==` pins in `mcp`-installing RUNs that are older than `floor`."""
    pins = [
        pin for run in _mcp_runs(dockerfile_text) for pin in PYDANTIC_PIN.findall(run)
    ]
    return [pin for pin in pins if Version(pin) < floor]


def _locked_version(lock_text: str, name: str) -> Version:
    """The version `uv.lock` records for the package called exactly `name`."""
    packages = tomllib.loads(lock_text)["package"]
    return Version(
        next(entry["version"] for entry in packages if entry["name"] == name)
    )


def _mcp_dockerfiles() -> list[str]:
    """Tracked Dockerfiles, repo-relative, with a RUN that installs `mcp`."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "*Dockerfile*"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    files = [name for name in listed if name and (ROOT / name).is_file()]
    return [name for name in files if _mcp_runs((ROOT / name).read_text())]


def test_every_image_that_installs_mcp_pins_pydantic() -> None:
    """Unpinned, `mcp` takes the newest pydantic, which broke demo-mcp's oracle."""
    installing = _mcp_dockerfiles()
    assert installing, "the scan found no Dockerfile that installs mcp"
    # Review 2026-12-06: this checks that a pin is there, and the next test its floor.
    # No list of good versions: a pin that breaks `mcp` fails the demo's oracle run.
    unpinned = [
        name for name in installing if _installs_mcp_unpinned((ROOT / name).read_text())
    ]
    assert unpinned == [], (
        f"these Dockerfiles install mcp without pydantic== in that RUN: {unpinned}"
    )


@pytest.mark.parametrize(
    "dockerfile",
    [
        pytest.param(name, marks=FROZEN_WORLD if WORLD.fullmatch(name) else ())
        for name in _mcp_dockerfiles()
    ],
)
def test_the_pydantic_pin_is_no_older_than_the_floor(dockerfile: str) -> None:
    """An image's pydantic is no older than `uv.lock`'s (rule 4) or the advisory fix."""
    main = _locked_version((ROOT / "uv.lock").read_text(), "pydantic")
    floor = max(main, PYDANTIC_ADVISORY_FLOOR)
    assert _pins_below((ROOT / dockerfile).read_text(), floor) == []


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
    [("2.13.5", True), ("2.9.0", True), ("2.14.0", False), ("2.15.1", False)],
)
def test_a_pin_older_than_the_floor_is_named(pin: str, below: bool) -> None:
    """Versions compare as versions, so 2.9.0 is older than 2.14.0."""
    run = f"RUN pip install mcp==1.30.0 pydantic=={pin}\n"
    assert _pins_below(run, Version("2.14.0")) == ([pin] if below else [])


def test_a_pin_outside_the_mcp_run_is_not_compared() -> None:
    """The floor is read where `mcp` is installed, not on another RUN's pydantic."""
    assert _pins_below("RUN pip install pydantic==2.13.5\n", Version("2.14.0")) == []


def test_the_locked_version_is_read_by_exact_package_name() -> None:
    """`pydantic-core` and `pydantic-settings` do not stand in for `pydantic`."""
    lock = (
        '[[package]]\nname = "pydantic-core"\nversion = "2.50.5"\n\n'
        '[[package]]\nname = "pydantic"\nversion = "2.14.0"\n\n'
        '[[package]]\nname = "pydantic-settings"\nversion = "2.15.0"\n'
    )
    assert _locked_version(lock, "pydantic") == Version("2.14.0")


def test_a_tracked_path_with_a_space_is_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`git ls-files -z` prints a name whole, so a space does not split the path."""
    name = "odd dir/Dockerfile"
    (tmp_path / "odd dir").mkdir()
    (tmp_path / name).write_text("RUN pip install mcp==1.13.1\n")

    def fake_git(args: list[str], **_: object) -> "subprocess.CompletedProcess[str]":
        """Print the one tracked name as git does with and without `-z`."""
        end = "\0" if "-z" in args else "\n"
        return subprocess.CompletedProcess(args, 0, stdout=name + end)

    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    monkeypatch.setattr(subprocess, "run", fake_git)
    assert _mcp_dockerfiles() == [name]
