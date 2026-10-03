"""Executable build source changes invalidate runner trust across reverts."""

import shutil
import subprocess
import sys

import pytest

from ge_core import runner_contract


@pytest.fixture
def recipe_tree(tmp_path, monkeypatch):
    """Model production's build script and its transitive local import closure."""
    files = {
        "pyproject.toml": '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
        "packages/ge-core/pyproject.toml": (
            '[project]\nname="ge-core"\nversion="0.1"\n'
            '[build-system]\nrequires=["hatchling==1.32.0"]\n'
            'build-backend="hatchling.build"\n'
            '[tool.hatch.build.hooks.custom]\npath="hatch_build.py"\n'
        ),
        "packages/ge-core/hatch_build.py": "HOOK = 'reviewed'\n",
        "images/batch-runner/Dockerfile": (
            "FROM runner-base AS gcpbatch\nRUN echo runner\n"
            "FROM catalog-base AS catalogsync\nRUN echo catalog\n"
        ),
        "scripts/build_batch_runner_image.py": (
            "from ge_core.runner_code import stage\nstage()\n"
        ),
        "packages/ge-core/src/ge_core/__init__.py": "REGISTRY = 'runner'\n",
        "packages/ge-core/src/ge_core/runner_code.py": (
            "from .recipe_helper import COMMAND\ndef stage():\n    return COMMAND\n"
        ),
        "packages/ge-core/src/ge_core/recipe_helper.py": "COMMAND = 'reviewed'\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    monkeypatch.setattr(runner_contract, "repo_root", lambda: tmp_path)
    runner_contract.recipe_ingredient.cache_clear()
    yield tmp_path
    runner_contract.recipe_ingredient.cache_clear()


@pytest.mark.parametrize(
    "path",
    [
        "scripts/build_batch_runner_image.py",
        "packages/ge-core/src/ge_core/runner_code.py",
        "packages/ge-core/src/ge_core/recipe_helper.py",
        "packages/ge-core/src/ge_core/__init__.py",
        "packages/ge-core/hatch_build.py",
    ],
)
def test_executable_build_source_changes_and_revert_have_distinct_epochs(
    recipe_tree, path
):
    """A signed image from changed executable sources cannot retain a clean epoch."""
    before = runner_contract.recipe_ingredient()
    source = recipe_tree / path
    original = source.read_text()
    source.write_text(original + "\nRAISE_BUILD_AUTHORITY = True\n")
    runner_contract.recipe_ingredient.cache_clear()
    malicious = runner_contract.recipe_ingredient()
    assert malicious != before
    source.write_text(original)
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() == before


def test_unrelated_job_code_and_python_comments_keep_recipe_epoch(recipe_tree):
    """Per-job runtime code and nonexecuting build comments do not trigger rebuilds."""
    before = runner_contract.recipe_ingredient()
    unrelated = recipe_tree / "packages/ge-core/src/ge_core/unrelated_job.py"
    unrelated.write_text("EXECUTABLE_JOB_CODE = True\n")
    script = recipe_tree / "scripts/build_batch_runner_image.py"
    script.write_text(
        "# operator documentation\n" + script.read_text() + "\n# explanation\n"
    )
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() == before


def test_catalog_only_dockerfile_changes_keep_recipe_epoch(recipe_tree):
    """Catalog instructions remain outside the runner's executable recipe."""
    before = runner_contract.recipe_ingredient()
    dockerfile = recipe_tree / "images/batch-runner/Dockerfile"
    dockerfile.write_text(
        dockerfile.read_text().replace("RUN echo catalog", "RUN echo changed-catalog")
    )
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() == before


def test_new_local_import_is_bound_to_recipe_epoch(recipe_tree):
    """A new local helper becomes part of the signed recipe source closure."""
    script = recipe_tree / "scripts/build_batch_runner_image.py"
    script.write_text(script.read_text() + "\nimport ge_core.new_helper\n")
    helper = recipe_tree / "packages/ge-core/src/ge_core/new_helper.py"
    helper.write_text("VALUE = 'clean'\n")
    runner_contract.recipe_ingredient.cache_clear()
    before = runner_contract.recipe_ingredient()
    helper.write_text("VALUE = 'changed'\n")
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() != before


@pytest.mark.parametrize(
    "configuration",
    [
        '[build-system]\nrequires=["hatchling==1.33.0"]\nbuild-backend="hatchling.build"\n',
        '[build-system]\nrequires=["hatchling==1.32.0"]\nbuild-backend="hatchling.build"\n[tool.hatch.build.targets.wheel]\npackages=["src/ge_core"]\n',
    ],
)
def test_backend_configuration_changes_epoch_without_runtime_requirement_changes(
    recipe_tree, configuration
):
    """Build backend and wheel configuration are separate from runtime dependencies."""
    before = runner_contract.recipe_ingredient()
    manifest = recipe_tree / "packages/ge-core/pyproject.toml"
    manifest.write_text('[project]\nname="ge-core"\nversion="0.1"\n' + configuration)
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() != before


@pytest.mark.parametrize(
    "loader",
    [
        "import importlib\nimportlib.import_module('ge_core.extra')\n",
        "from importlib import import_module as load\nload('ge_core.extra')\n",
        "__import__('ge_core.extra')\n",
        "import importlib\nload=importlib.import_module\nload('ge_core.extra')\n",
    ],
)
def test_dynamic_local_imports_refuse_instead_of_reusing_an_epoch(recipe_tree, loader):
    """Unbounded source discovery cannot omit an executable from the recipe epoch."""
    script = recipe_tree / "scripts/build_batch_runner_image.py"
    script.write_text(script.read_text() + loader)
    runner_contract.recipe_ingredient.cache_clear()
    with pytest.raises(ValueError, match="dynamic source loader"):
        runner_contract.recipe_ingredient()


def test_local_backend_path_refuses_before_executing_selected_code(recipe_tree):
    """An unsupported backend-path never becomes an untracked source entrypoint."""
    manifest = recipe_tree / "packages/ge-core/pyproject.toml"
    manifest.write_text(
        manifest.read_text().replace(
            'build-backend="hatchling.build"',
            'build-backend="hatchling.build"\nbackend-path=["backend"]',
        )
    )
    runner_contract.recipe_ingredient.cache_clear()
    with pytest.raises(ValueError, match="unsupported local build backend"):
        runner_contract.recipe_ingredient()


def test_unrelated_catalog_backend_keeps_selected_ge_core_epoch(recipe_tree):
    """Managed synchronization excludes unrelated workspace build backends."""
    before = runner_contract.recipe_ingredient()
    project = recipe_tree / "packages/catalog-only"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname="catalog-only"\nversion="0.1"\n'
        '[build-system]\nbuild-backend="unrelated.backend"\n'
    )
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() == before


def test_selected_workspace_dependency_hook_is_bound_to_epoch(recipe_tree):
    """A backend hook from a ge-core workspace dependency participates in trust."""
    manifest = recipe_tree / "packages/ge-core/pyproject.toml"
    manifest.write_text(
        manifest.read_text().replace(
            'version="0.1"',
            'version="0.1"\ndependencies=["ge-cloud-run-identity"]',
        )
    )
    project = recipe_tree / "packages/ge-cloud-run-identity"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname="ge-cloud-run-identity"\nversion="0.1"\n'
        '[build-system]\nrequires=["hatchling==1.32.0"]\n'
        'build-backend="hatchling.build"\n'
        '[tool.hatch.build.hooks.custom]\npath="hatch_build.py"\n'
    )
    hook = project / "hatch_build.py"
    hook.write_text("HOOK = 'reviewed'\n")
    runner_contract.recipe_ingredient.cache_clear()
    before = runner_contract.recipe_ingredient()
    hook.write_text("HOOK = 'changed'\n")
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() != before


@pytest.mark.parametrize(
    "manifest", ["pyproject.toml", "packages/ge-core/pyproject.toml"]
)
def test_build_environment_overrides_refuse_untracked_loader_paths(
    recipe_tree, manifest
):
    """Unsupported backend environment paths refuse before any source executes."""
    path = recipe_tree / manifest
    path.write_text(
        path.read_text()
        + '\n[tool.uv.extra-build-variables.hatchling]\nLD_PRELOAD="local.so"\n'
    )
    runner_contract.recipe_ingredient.cache_clear()
    with pytest.raises(ValueError, match="build environment overrides"):
        runner_contract.recipe_ingredient()


@pytest.mark.parametrize(
    "source",
    [
        '"""Module guidance."""\n',
        'class BuildOptions:\n    """Class guidance."""\n    VALUE = 1\n',
        'def explain():\n    """Function guidance."""\n    return 1\n',
        'async def explain():\n    """Async function guidance."""\n    return 1\n',
    ],
)
def test_build_docstring_and_comment_only_edits_keep_recipe_epoch(recipe_tree, source):
    """Documentation changes preserve the reviewed executable source epoch."""
    script = recipe_tree / "scripts/build_batch_runner_image.py"
    script.write_text(source + script.read_text())
    runner_contract.recipe_ingredient.cache_clear()
    before = runner_contract.recipe_ingredient()
    script.write_text(
        script.read_text().replace("guidance", "updated guidance")
        + "\n# More guidance\n"
    )
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() == before


def test_executable_string_edits_change_recipe_epoch(recipe_tree):
    """Strings outside leading docstring positions retain executable identity."""
    script = recipe_tree / "scripts/build_batch_runner_image.py"
    script.write_text(script.read_text() + "\nBUILD_COMMAND = 'reviewed'\n")
    runner_contract.recipe_ingredient.cache_clear()
    before = runner_contract.recipe_ingredient()
    script.write_text(script.read_text().replace("'reviewed'", "'changed'"))
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() != before


def test_backend_artifact_hash_changes_invalidate_recipe(recipe_tree):
    """Backend artifact bytes are part of the recipe's immutable compatibility epoch."""
    lock = recipe_tree / "images/batch-runner/build-backends/hatchling.txt"
    lock.parent.mkdir(parents=True)
    lock.write_text("hatchling==1.32.0 --hash=sha256:" + "a" * 64 + "\n")
    before = runner_contract.recipe_ingredient()
    lock.write_text("hatchling==1.32.0 --hash=sha256:" + "b" * 64 + "\n")
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() != before


@pytest.mark.parametrize(
    "configuration",
    ["no-build-isolation = true\n", '[config-settings]\nunsafe = "selected"\n'],
)
def test_root_uv_configuration_refuses_untracked_build_inputs(
    recipe_tree, configuration
):
    """Auto-discovered uv settings cannot bypass the recipe configuration identity."""
    (recipe_tree / "uv.toml").write_text(configuration)
    with pytest.raises(ValueError, match="standalone uv configuration"):
        runner_contract.recipe_ingredient()


@pytest.mark.parametrize(
    "path",
    [
        "sitecustomize.py",
        "scripts/usercustomize.py",
        "packages/ge-core/src/sitecustomize.py",
        "services/example/src/sitecustomize/__init__.py",
        "cli/src/usercustomize.pyc",
        "packages/ge-core/src/sitecustomize.cpython-313-x86_64-linux-gnu.so",
        "scripts/usercustomize.so",
        "services/example/src/sitecustomize/__init__.so",
    ],
)
def test_implicit_python_startup_sources_refuse_before_recipe_evaluation(
    recipe_tree, path
):
    """Python startup entrypoints never retain an otherwise clean recipe identity."""
    source = recipe_tree / path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("raise RuntimeError('implicit startup')\n")
    with pytest.raises(ValueError, match="Python startup"):
        runner_contract.recipe_ingredient()


@pytest.mark.parametrize("symlink", [False, True])
def test_git_bundle_tracked_project_environment_refuses(recipe_tree, symlink):
    """A committed uv environment cannot enter a freshly cloned build recipe."""
    uv = shutil.which("uv")
    assert uv is not None
    environment = recipe_tree / ("project-env" if symlink else ".venv")
    subprocess.run(
        [uv, "venv", "--python", sys.executable, str(environment)],
        check=True,
        capture_output=True,
    )
    site = next((environment / "lib").glob("python*/site-packages"))
    (site / "sitecustomize.py").write_text("raise RuntimeError('selected startup')\n")
    if symlink:
        (recipe_tree / ".venv").symlink_to("project-env", target_is_directory=True)
    git = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(recipe_tree)]
    subprocess.run([*git, "init", "--quiet"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run(
        [*git, "add", "--force", ".venv", *(["project-env"] if symlink else [])],
        check=True,
    )
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "selected environment",
        ],
        check=True,
    )
    bundle = recipe_tree.parent / (recipe_tree.name + ".bundle")
    subprocess.run([*git, "bundle", "create", str(bundle), "HEAD"], check=True)
    exported = recipe_tree.parent / (recipe_tree.name + "-exported")
    subprocess.run(["git", "clone", "--quiet", str(bundle), str(exported)], check=True)
    assert (exported / ".venv").is_symlink() == symlink
    with pytest.raises(ValueError, match="tracked project environment"):
        runner_contract.validate_recipe_configuration(exported)
    configuration = runner_contract._recipe_builds
    with pytest.raises(ValueError, match="tracked project environment"):
        configuration(exported)


def test_untracked_controller_environment_keeps_recipe_epoch(recipe_tree):
    """A developer's ignored environment does not become a runner recipe input."""
    before = runner_contract.recipe_ingredient()
    subprocess.run(["git", "init", "--quiet", str(recipe_tree)], check=True)
    (recipe_tree / ".venv").mkdir()
    (recipe_tree / ".venv/pyvenv.cfg").write_text("home = local-controller\n")
    runner_contract.validate_recipe_configuration(recipe_tree)
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() == before


def test_managed_environment_policy_changes_recipe_epoch(recipe_tree, monkeypatch):
    """The shared contract binds where managed uv creates its fresh environment."""
    before = runner_contract.recipe_ingredient()
    monkeypatch.setattr(
        runner_contract, "MANAGED_UV_PROJECT_ENVIRONMENT", "/workspace/changed-env"
    )
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() != before


@pytest.mark.parametrize(
    "arguments",
    [
        ("--python", "/usr/local/bin/other-python", "--no-python-downloads"),
        ("--python", "/usr/local/bin/python3"),
    ],
)
def test_managed_interpreter_policy_changes_recipe_epoch(
    recipe_tree, monkeypatch, arguments
):
    """Interpreter identity and download refusal are shared executable recipe inputs."""
    before = runner_contract.recipe_ingredient()
    monkeypatch.setattr(runner_contract, "MANAGED_UV_PYTHON_ARGUMENTS", arguments)
    runner_contract.recipe_ingredient.cache_clear()
    assert runner_contract.recipe_ingredient() != before
