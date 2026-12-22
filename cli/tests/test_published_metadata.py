"""Published CLI packages keep their metadata self-contained."""

import importlib.util
import re
import sys
import tomllib
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = (ROOT / "cli", ROOT / "packages/ge-cli-core")
PACKAGE_NAMES = ("standardenvs", "standardenvs-core")
EXACT_REQUIREMENT = re.compile(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+")
HOOK_MODULES = (
    "hatchling",
    "hatchling.builders",
    "hatchling.builders.hooks",
    "hatchling.builders.hooks.plugin",
    "hatchling.builders.hooks.plugin.interface",
)


def _project(directory: Path) -> dict:
    """Read the metadata from a package's source tree."""
    return tomllib.loads((directory / "pyproject.toml").read_text())


@pytest.mark.parametrize("directory", PACKAGES, ids=PACKAGE_NAMES)
def test_published_dependencies_are_exact(directory: Path) -> None:
    """The standalone package has no unpinned or platform-only dependency."""
    for requirement in _project(directory)["project"]["dependencies"]:
        assert EXACT_REQUIREMENT.fullmatch(requirement), requirement
        assert requirement.split("==", 1)[0].lower().replace("_", "-") != "ge-core"


def test_cli_pins_its_core_version() -> None:
    """The CLI requires exactly the version of its companion distribution."""
    cli, core = (_project(directory)["project"] for directory in PACKAGES)
    assert cli["name"] == "standardenvs"
    assert core["name"] == "standardenvs-core"
    assert cli["scripts"]["se"] == cli["scripts"]["ge"] == "ge_cli._entry:main"
    assert f"standardenvs-core=={core['version']}" in cli["dependencies"]


@pytest.mark.parametrize("directory", PACKAGES, ids=PACKAGE_NAMES)
def test_published_project_urls_are_public(directory: Path) -> None:
    """Every PyPI project link points to a public Standard Environments page."""
    assert _project(directory)["project"]["urls"] == {
        "Homepage": "https://standardenvs.com/",
        "Documentation": "https://standardenvs.com/docs/cli",
        "Support": "https://standardenvs.com/contact/",
        "Repository": "https://github.com/standard-envs/standard-environments",
        "Issues": "https://github.com/standard-envs/standard-environments/issues",
    }


@pytest.mark.parametrize("directory", PACKAGES, ids=PACKAGE_NAMES)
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
        "hatch_build.py",
    ]


def _load_sdist_hook(directory: Path, monkeypatch: pytest.MonkeyPatch) -> type:
    """Load the package build hook against a stub Hatchling interface."""
    for name in HOOK_MODULES:
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))

    class BuildHookInterface:
        """Minimal stand-in for Hatchling's build hook base class."""

        def __init__(
            self,
            root: str,
            config: dict,
            build_config: object,
            metadata: object,
            directory: str,
            target_name: str,
            app: object = None,
        ) -> None:
            """Store the build root and target name, matching Hatchling."""
            self.root = root
            self.target_name = target_name

    monkeypatch.setattr(
        sys.modules[HOOK_MODULES[-1]],
        "BuildHookInterface",
        BuildHookInterface,
        raising=False,
    )
    module_name = f"sdist_hook_{directory.name.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(
        module_name, directory / "hatch_build.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CustomBuildHook


@pytest.mark.parametrize("directory", PACKAGES, ids=PACKAGE_NAMES)
def test_sdist_hook_is_registered(directory: Path) -> None:
    """Each published package registers its sdist custom build hook."""
    sdist = _project(directory)["tool"]["hatch"]["build"]["targets"]["sdist"]
    assert sdist["hooks"]["custom"] == {"path": "hatch_build.py"}
    assert (directory / "hatch_build.py").is_file()


@pytest.mark.parametrize("directory", PACKAGES, ids=PACKAGE_NAMES)
def test_sdist_hook_excludes_gitignore(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sdist hook drops .gitignore entries and leaves package metadata intact."""
    hook_cls = _load_sdist_hook(directory, monkeypatch)
    build_data: dict[str, dict[str, str]] = {
        "force_include": {
            str(ROOT / ".gitignore"): ".gitignore",
            str(directory / ".gitignore"): ".gitignore",
            str(directory / "pyproject.toml"): "pyproject.toml",
            str(directory / "README.md"): "README.md",
            str(directory / "LICENSE"): "LICENSE",
            str(directory / "hatch_build.py"): "hatch_build.py",
        }
    }

    hook_cls(str(directory), {}, None, None, str(directory), "sdist").initialize(
        "standard", build_data
    )

    assert ".gitignore" not in build_data["force_include"].values()
    assert set(build_data["force_include"].values()) == {
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "hatch_build.py",
    }

    wheel_data = {"force_include": {str(ROOT / ".gitignore"): ".gitignore"}}
    hook_cls(str(directory), {}, None, None, str(directory), "wheel").initialize(
        "standard", wheel_data
    )
    assert wheel_data["force_include"] == {str(ROOT / ".gitignore"): ".gitignore"}
