"""Published CLI packages keep their metadata self-contained."""

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = (ROOT / "cli", ROOT / "packages/ge-cli-core")
EXACT_REQUIREMENT = re.compile(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+")


def _project(directory: Path) -> dict:
    """Read the metadata from a package's source tree."""
    return tomllib.loads((directory / "pyproject.toml").read_text())


@pytest.mark.parametrize("directory", PACKAGES, ids=("ge-cli", "ge-cli-core"))
def test_published_dependencies_are_exact(directory: Path) -> None:
    """The standalone package has no unpinned or platform-only dependency."""
    for requirement in _project(directory)["project"]["dependencies"]:
        assert EXACT_REQUIREMENT.fullmatch(requirement), requirement
        assert requirement.split("==", 1)[0].lower().replace("_", "-") != "ge-core"


def test_cli_pins_its_core_version() -> None:
    """The CLI requires exactly the version of its companion distribution."""
    version = _project(PACKAGES[1])["project"]["version"]
    assert f"ge-cli-core=={version}" in _project(PACKAGES[0])["project"]["dependencies"]


@pytest.mark.parametrize("directory", PACKAGES, ids=("ge-cli", "ge-cli-core"))
def test_published_package_files(directory: Path) -> None:
    """Metadata identifies the license, readme, Python floor and sdist inputs."""
    document = _project(directory)
    project = document["project"]
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE"]
    assert all((directory / name).is_file() for name in project["license-files"])
    assert (directory / project["readme"]).is_file()
    assert project["requires-python"] == ">=3.12"
    assert document["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"] == [
        "src",
        "README.md",
        "LICENSE",
    ]
