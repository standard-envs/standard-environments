"""The runner-image contract: what the image itself must supply, now that each
job ships its own ge-core (`runner_code`). Only a toolchain change moves it.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import subprocess
import tomllib
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from ge_core import runner_bootstrap
from ge_core.harbor.pin import PinUnreadable, harbor_pin

#: OCI label baked at build: the Harbor fork commit the image installs.
HARBOR_COMMIT_LABEL = "ge.harbor.commit"
#: OCI label baked at build: `requirements_digest` of the installed lock export.
REQUIREMENTS_LABEL = "ge.requirements"
#: OCI label baked at build: `bootstrap_ingredient()` of the entrypoint script.
BOOTSTRAP_LABEL = "ge.bootstrap"
#: OCI label for executable runner recipe inputs.
RECIPE_LABEL = "ge.recipe"
#: A readiness poll must not add a registry round trip per call.
READINESS_CACHE_TTL_SECONDS = 60.0
#: Managed uv never discovers an environment inside selected source.
MANAGED_UV_PROJECT_ENVIRONMENT = "/workspace/runner-venv"
#: Selected source cannot choose or download the managed interpreter.
MANAGED_UV_PYTHON_ARGUMENTS = (
    "--python",
    "/usr/local/bin/python3",
    "--no-python-downloads",
)
#: Set by a deploy to override the computed digest (233c-2).
_CONTRACT_ENV = "GE_RUNNER_CONTRACT"
_GIT_TIMEOUT_SECONDS = 5.0
logger = logging.getLogger(__name__)


class CheckoutSourceUnavailable(RuntimeError):
    """A checkout exists but its source commit could not be resolved."""


#: Variables that point git at some other repository than `cwd`.
_REPOSITORY_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
    }
)
_HEX_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MAX_REF_DEPTH = 8


def _git_dir_of(root: Path) -> Path | None:
    """The git directory of checkout `root`: its `.git` directory, or the target of a
    worktree or submodule `.git` file (`gitdir: <path>`), `None` when unreadable."""
    marker = root / ".git"
    if marker.is_dir():
        return marker
    try:
        text = marker.read_text().strip()
    except OSError:
        return None
    if not text.startswith("gitdir: "):
        return None  # git itself rejects "gitdir:" without the space
    target = Path(text.removeprefix("gitdir: ").strip())
    return target if target.is_absolute() else (root / target).resolve()


# git's safe.directory ownership refusal is not mirrored: a worker reads its own
# checkout, and the recipe and lock files are read from it without git anyway.
@lru_cache(maxsize=16)
def _checkout_root(start: Path) -> Path | None:
    """The nearest ancestor of `start` holding a `.git`, found without running git."""
    for candidate in (start, *start.parents):
        marker = candidate / ".git"
        if marker.is_file():
            return candidate  # a gitfile is a checkout; a broken one is git's to report
        # An empty or half-made `.git` directory is not a repository; git skips it too.
        if marker.is_dir() and (marker / "HEAD").is_file():
            return candidate
    return None


def repo_root(cwd: Path | None = None) -> Path | None:
    """The checkout `cwd` belongs to, `None` for an install with no `.git`.
    Never runs git, so a crashing git cannot make a checkout look deployed."""
    return _checkout_root((cwd or Path(__file__)).resolve())


def _read_ref(git_dir: Path, common_dir: Path, ref: str, depth: int = 0) -> str | None:
    """A ref's commit: the loose file, else `packed-refs`, following symbolic refs."""
    if depth > _MAX_REF_DEPTH or not ref.startswith("refs/") or ".." in ref.split("/"):
        return None
    # Only these namespaces are per-worktree; every other ref lives in the common dir.
    per_worktree = ref.startswith(("refs/bisect/", "refs/worktree/", "refs/rewritten/"))
    for directory in (git_dir,) if per_worktree else (common_dir,):
        try:
            value = (directory / ref).read_text().strip()
        except FileNotFoundError:
            continue  # any other read error escapes, and git decides
        if value.startswith("ref:"):
            return _read_ref(git_dir, common_dir, value[4:].strip(), depth + 1)
        return value if _HEX_COMMIT.fullmatch(value) else None
    try:
        packed = (common_dir / "packed-refs").read_text()
    except OSError:
        return None
    for line in packed.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and _HEX_COMMIT.fullmatch(parts[0]):
            return parts[0]
    return None


def _commit_from_git_dir(root: Path) -> str | None:
    """`HEAD` read from the repository files, `None` when they cannot be read."""
    git_dir = _git_dir_of(root)
    if git_dir is None:
        return None
    try:
        common = Path((git_dir / "commondir").read_text().strip())
    except FileNotFoundError:
        common_dir = git_dir
    else:
        common_dir = common if common.is_absolute() else (git_dir / common).resolve()
        if not common_dir.is_dir():
            return None  # git rejects a linked worktree without its common dir
    try:
        head = (git_dir / "HEAD").read_text().strip()
    except OSError:
        return None
    if head.startswith("ref:"):
        return _read_ref(git_dir, common_dir, head[4:].strip())
    return head if _HEX_COMMIT.fullmatch(head) else None


def _commit_from_git(root: Path) -> str:
    """`git rev-parse HEAD`; a failure names the command, status or signal, stderr."""
    command = ["git", "rev-parse", "HEAD"]
    try:
        result = subprocess.run(
            command,
            cwd=root,
            env={k: v for k, v in os.environ.items() if k not in _REPOSITORY_ENV},
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckoutSourceUnavailable(
            f"cannot resolve the source commit of {root}: {command} failed: {exc}"
        ) from exc
    commit = result.stdout.strip()
    if result.returncode != 0 or not _HEX_COMMIT.fullmatch(commit):
        status = (
            f"signal {-result.returncode}"
            if result.returncode < 0
            else f"exit code {result.returncode}"
        )
        raise CheckoutSourceUnavailable(
            f"cannot resolve the source commit of {root}: {command} ended with "
            f"{status}; stderr: {result.stderr.strip() or '(empty)'}"
        )
    return commit


def source_commit(root: Path) -> str:
    """The commit at `root`, read now from the repository files.
    Git runs only if they cannot be read; its failure raises with the real cause."""
    try:
        read = _commit_from_git_dir(root)
    except (OSError, ValueError):  # undecodable ref files are unreadable, not fatal
        read = None
    return read or _commit_from_git(root)


def harbor_commit_ingredient() -> str:
    """What the image's `ge.harbor.commit` label carries for this pin: the fork
    commit, else the version identity, else `unpinned`."""
    try:
        pin = harbor_pin()
    except PinUnreadable:
        return "unpinned"
    return pin.commit or pin.identity


def bootstrap_ingredient() -> str:
    return hashlib.sha256(Path(runner_bootstrap.__file__).read_bytes()).hexdigest()[:16]


def _recipe_module(root: Path, module: str) -> Path | None:
    """Locate a build import within this checkout's workspace source roots."""
    roots = [
        root,
        *root.glob("packages/*/src"),
        *root.glob("services/*/src"),
        root / "cli/src",
    ]
    for source_root in roots:
        relative = Path(*module.split("."))
        for path in [
            source_root / relative.with_suffix(".py"),
            source_root / relative / "__init__.py",
        ]:
            if path.is_file():
                return path
    return None


def _recipe_imports(tree: ast.Module, package: str) -> set[str]:
    """Find static local imports without executing selected build source."""
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parent = package.split(".") if package else []
            parent = parent[: len(parent) - node.level + 1] if node.level else []
            parts = [*parent, *node.module.split(".")] if node.module else parent
            module = ".".join(parts)
            modules.add(module)
            modules.update(".".join([*parts, alias.name]) for alias in node.names)
    return modules


def _recipe_hooks(config: dict, project: Path) -> list[Path]:
    """Bind supported Hatch hooks; unknown executable entrypoints refuse."""
    paths: list[Path] = []
    for name, value in config.items():
        if name == "hooks":
            for hook, options in value.items():
                if hook != "custom":
                    raise ValueError("runner recipe has an unsupported build hook")
                path = (project / options.get("path", "hatch_build.py")).resolve()
                if not path.is_relative_to(project.resolve()) or path.suffix != ".py":
                    raise ValueError("runner recipe has an unsupported hook path")
                paths.append(path)
        elif isinstance(value, dict):
            paths.extend(_recipe_hooks(value, project))
    return paths


def _recipe_environment(uv: dict) -> dict:
    """Unsupported backend execution overrides fail before selecting source."""
    if any(
        uv.get(key)
        for key in {
            "extra-build-variables",
            "extra-build-dependencies",
            "config-settings",
            "no-build-isolation",
            "no-build-isolation-package",
        }
    ):
        raise ValueError("runner recipe has unsupported build environment overrides")
    return {
        key: value
        for key, value in uv.items()
        if key
        not in {
            "sources",
            "workspace",
            "exclude-newer",
            "exclude-newer-package",
        }
    }


def validate_recipe_configuration(root: Path) -> None:
    """Refuse auto-discovered configuration and implicit Python startup entrypoints."""
    environment = root / ".venv"
    if (root / ".git").exists() or environment.exists() or environment.is_symlink():
        tracked = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--",
                ".venv",
            ],
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
        if tracked.returncode or tracked.stdout:
            raise ValueError(
                "runner recipe has unsupported tracked project environment"
            )
    if (root / "uv.toml").exists():
        raise ValueError("runner recipe has unsupported standalone uv configuration")
    source_roots = [
        root,
        root / "scripts",
        *root.glob("packages/*/src"),
        *root.glob("services/*/src"),
        root / "cli/src",
    ]
    for source_root in source_roots:
        for name in ("sitecustomize", "usercustomize"):
            if any(
                (source_root / (name + suffix)).exists()
                for suffix in (".py", ".pyc", "/__init__.py", "/__init__.pyc")
            ) or any(
                path.is_file()
                for pattern in (
                    name + ".so",
                    name + ".*.so",
                    name + "/__init__.so",
                    name + "/__init__.*.so",
                )
                for path in source_root.glob(pattern)
            ):
                raise ValueError("runner recipe has unsupported Python startup source")


def _recipe_builds(root: Path) -> tuple[str, list[Path]]:
    """Bind ge-core's selected workspace backend configuration and hook sources."""
    validate_recipe_configuration(root)
    config = tomllib.loads((root / "pyproject.toml").read_text())
    uv = config.get("tool", {}).get("uv", {})
    workspace = uv.get("workspace", {})
    members: dict[str, tuple[Path, dict]] = {}
    for pattern in workspace.get("members", []):
        for project in root.glob(pattern):
            if any(
                project.match(excluded) for excluded in workspace.get("exclude", [])
            ):
                continue
            manifest = project / "pyproject.toml"
            if manifest.is_file():
                data = tomllib.loads(manifest.read_text())
                members[data["project"]["name"].replace("_", "-").lower()] = (
                    project,
                    data,
                )
    if "ge-core" not in members:
        raise ValueError("runner recipe requires the ge-core workspace member")
    environment = _recipe_environment(uv)
    if uv.get("default-groups", ["dev"]) not in [[], ["dev"]]:
        raise ValueError("runner recipe has unsupported default dependency groups")
    selected: dict[str, dict] = {}
    hooks: list[Path] = []
    pending = {"ge-core"}
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        project, data = members[name]
        backend = data.get("build-system", {})
        if backend.get("build-backend") != "hatchling.build" or backend.get(
            "backend-path"
        ):
            raise ValueError("runner recipe has an unsupported local build backend")
        hatch = data.get("tool", {}).get("hatch", {})
        if data["project"].get("dynamic") or hatch.get("version", {}).get("source"):
            raise ValueError("runner recipe has unsupported dynamic build metadata")
        member_uv = data.get("tool", {}).get("uv", {})
        selected[name] = {
            "build-system": backend,
            "hatch": hatch,
            "build-environment": _recipe_environment(member_uv),
        }
        hooks.extend(_recipe_hooks(hatch, project))
        dependencies = [
            *data["project"].get("dependencies", []),
            *backend.get("requires", []),
        ]
        dependency_names = {
            re.split(r"[\[<>=!~ @;]", dependency, maxsplit=1)[0]
            .replace("_", "-")
            .lower()
            for dependency in dependencies
        }
        selected[name]["sources"] = {
            dependency: source
            for dependency, source in {
                **uv.get("sources", {}),
                **member_uv.get("sources", {}),
            }.items()
            if dependency.replace("_", "-").lower() in dependency_names
        }
        pending.update(dependency_names.intersection(members))
    return json.dumps(
        {
            "environment": environment,
            "members": selected,
            "managed-project-environment": MANAGED_UV_PROJECT_ENVIRONMENT,
            "managed-python-arguments": MANAGED_UV_PYTHON_ARGUMENTS,
        },
        sort_keys=True,
    ), hooks


def _refuse_dynamic_recipe_loaders(tree: ast.Module) -> None:
    """Dynamic source execution needs an explicit supported recipe entrypoint."""
    names = {
        "__import__",
        "exec",
        "eval",
        "import_module",
        "spec_from_file_location",
        "SourceFileLoader",
        "SourcelessFileLoader",
        "run_path",
        "run_module",
    }
    names.update(
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in names
    )
    for node in ast.walk(tree):
        if (isinstance(node, ast.Name) and node.id in names) or (
            isinstance(node, ast.Attribute) and node.attr in names
        ):
            raise ValueError("runner recipe has an unsupported dynamic source loader")


def _recipe_ast(tree: ast.Module) -> str:
    """Ignore leading documentation strings while retaining executable constants."""
    for node in ast.walk(tree):
        if (
            isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            )
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                del node.body[0]
    return ast.dump(tree, include_attributes=False)


def _recipe_sources(root: Path) -> str:
    """Hash the build script's local import closure, independent of comments."""
    pending = {
        "scripts.build_batch_runner_image": root / "scripts/build_batch_runner_image.py"
    }
    configuration, hooks = _recipe_builds(root)
    pending.update(
        {".".join(path.relative_to(root).with_suffix("").parts): path for path in hooks}
    )
    sources: dict[Path, str] = {}
    while pending:
        module, path = pending.popitem()
        if path in sources:
            continue
        tree = ast.parse(path.read_text())
        _refuse_dynamic_recipe_loaders(tree)
        sources[path] = _recipe_ast(tree)
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        for imported in _recipe_imports(tree, package):
            parts = imported.split(".")
            for index in range(1, len(parts) + 1):
                name = ".".join(parts[:index])
                dependency = _recipe_module(root, name)
                if dependency is None:
                    sibling = path.parent / Path(*name.split(".")).with_suffix(".py")
                    dependency = sibling if sibling.is_file() else None
                if dependency is not None and dependency not in sources:
                    pending[name] = dependency
    return (
        configuration
        + "\n"
        + "\n".join(
            f"{path.relative_to(root)}={sources[path]}" for path in sorted(sources)
        )
    )


def recipe_ingredient() -> str:
    """Bind runner Docker instructions and executable build source to its epoch."""
    root = repo_root()
    if root is None:
        raise ValueError("runner recipe requires a checkout or hosted metadata")
    recipe = (root / "images/batch-runner/Dockerfile").read_text()
    lines: list[str] = []
    catalog = False
    # Provider entrypoints affect runner bytes too; hashing only toolchain misses them.
    for line in recipe.splitlines():
        tokens = line.split()
        if tokens and tokens[0].upper() == "FROM":
            catalog = (
                len(tokens) >= 3
                and tokens[-2].upper() == "AS"
                and tokens[-1].lower() == "catalogsync"
            )
        if not catalog:
            lines.append(line)
    # Preserve literal heredoc content conservatively if the recipe gains one.
    if not any("<<" in line for line in lines):
        lines = [
            line
            for line in lines
            if line.strip()
            and (
                not line.lstrip().startswith("#")
                or re.match(r"\s*#\s*(syntax|escape|check)\s*=", line, re.IGNORECASE)
            )
        ]
    backends = []
    for path in sorted((root / "images/batch-runner/build-backends").glob("*.txt")):
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("runner build backend input leaves its checkout")
        backends.append(
            f"{path.relative_to(root)}={hashlib.sha256(path.read_bytes()).hexdigest()}"
        )
    return hashlib.sha256(
        ("\n".join(lines + backends) + "\n" + _recipe_sources(root)).encode()
    ).hexdigest()[:16]


def hosted_metadata() -> dict[str, str]:
    """Read the descriptor baked alongside the hosted runner wheels."""
    path = os.environ.get("GE_RUNNER_METADATA")
    if not path:
        return {}
    metadata = json.loads(Path(path).read_text())
    if not isinstance(metadata, dict):
        raise ValueError("invalid hosted runner metadata")
    contract = metadata.get("contract")
    if not isinstance(contract, str) or not contract.strip():
        raise ValueError("invalid hosted runner metadata: contract is required")
    return metadata


def describe_export_failure(exc: BaseException) -> str:
    """A failed requirements export in words: missing uv, or status and stderr."""
    if isinstance(exc, subprocess.CalledProcessError):
        status = (
            f"signal {-exc.returncode}"
            if exc.returncode < 0
            else f"exit code {exc.returncode}"
        )
        stderr = str(exc.stderr).strip() or "(empty)"
        return f"{exc.cmd} ended with {status}; stderr: {stderr}"
    if isinstance(exc, FileNotFoundError) and exc.filename in (None, "uv"):
        return "uv not found on PATH"
    return f"{type(exc).__name__}: {exc}"


def _requirements_ingredient() -> str:
    """This checkout's lock export digest; raises when the export fails."""
    root = repo_root()
    if root is None:
        raise FileNotFoundError("runner source checkout is unavailable")
    try:
        lock = hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest()
    except OSError:
        return _export_digest(root)
    return _lock_export_digest(root, lock)


@lru_cache(maxsize=16)
def _lock_export_digest(root: Path, lock: str) -> str:
    """One export per lock: the same `uv.lock` bytes always export the same pins."""
    return _export_digest(root)


def _export_digest(root: Path) -> str:
    """Run the lock export at `root` and digest it."""
    from ge_core.runner_code import export_requirements, requirements_digest

    return requirements_digest(export_requirements(root))


def requirements_ingredient() -> str | None:
    """This checkout's requirements digest, or `None` when unavailable."""
    try:
        return _requirements_ingredient()
    except (OSError, subprocess.SubprocessError):
        return None


def contract_digest(
    *, harbor_commit: str, requirements: str, bootstrap: str, recipe: str = ""
) -> str:
    """The one derivation the worker and an image's labels both go through."""
    hasher = hashlib.sha256()
    hasher.update(f"harbor_commit={harbor_commit}\n".encode())
    hasher.update(f"requirements={requirements}\n".encode())
    hasher.update(f"bootstrap={bootstrap}\n".encode())
    if recipe:
        hasher.update(f"recipe={recipe}\n".encode())
    return hasher.hexdigest()[:16]


def runner_contract_digest() -> str | None:
    """This process's contract: the Harbor pin, its dependency lock and the
    bootstrap it expects; `None` without a checkout, an error if the lock fails."""
    requirements = requirements_ingredient()
    if requirements is None:
        return None
    return contract_digest(
        harbor_commit=harbor_commit_ingredient(),
        requirements=requirements,
        bootstrap=bootstrap_ingredient(),
        recipe=recipe_ingredient(),
    )


def image_contract_digest(labels: Mapping[str, object]) -> str | None:
    """The contract a published image was built for, from its labels; `None`
    when any ingredient is missing, as on an image that still bakes code."""
    values = [
        labels.get(k)
        for k in (HARBOR_COMMIT_LABEL, REQUIREMENTS_LABEL, BOOTSTRAP_LABEL)
    ]
    if not all(isinstance(value, str) and value for value in values):
        return None
    harbor_commit, requirements, bootstrap = (str(value) for value in values)
    return contract_digest(
        harbor_commit=harbor_commit,
        requirements=requirements,
        bootstrap=bootstrap,
        recipe=str(labels.get(RECIPE_LABEL) or ""),
    )


#: A pull during the read re-reads the pair; a checkout still moving after this many
#: reads is left unpinned and the request held, as for an unreadable contract.
_SNAPSHOT_READS = 3


class _ContractUnavailable(Exception):
    """The checkout's contract could not be read, so no pair is kept."""

    def __init__(self, commit: str) -> None:
        """Keep the commit that was read, so callers still learn it."""
        super().__init__(commit)
        self.commit = commit


@lru_cache(maxsize=1)
def _checkout_snapshot(root: Path) -> tuple[str, str]:
    """`root`'s commit and runner contract read in one pass and kept for the process,
    so a later pull cannot pair one commit with another commit's toolchain."""
    commit = source_commit(root)
    for _ in range(_SNAPSHOT_READS):
        contract = runner_contract_digest()
        moved = source_commit(root)
        if moved == commit:
            break
        commit = moved
    else:
        raise _ContractUnavailable(commit)
    if contract is None:
        raise _ContractUnavailable(commit)
    return commit, contract


def checkout_snapshot(root: Path) -> tuple[str, str | None]:
    """This process's commit and the contract read with it, from one call; the
    contract is `None` while it cannot be read, and nothing is kept until it can."""
    try:
        return _checkout_snapshot(root)
    except _ContractUnavailable as exc:
        return exc.commit, None


def pinned_contract() -> str | None:
    """`GE_RUNNER_CONTRACT` if a deploy set it, else hosted metadata's contract."""
    env = os.environ.get(_CONTRACT_ENV, "").strip()
    if env:
        return env
    metadata = hosted_metadata()
    return metadata["contract"] if metadata else None


def worker_runner_contract_digest() -> str | None:
    """A deploy's pinned contract, else this process's checkout snapshot."""
    pinned = pinned_contract()
    if pinned:
        return pinned
    root = repo_root()
    if root is None:
        return runner_contract_digest()
    try:
        return checkout_snapshot(root)[1]
    except CheckoutSourceUnavailable:
        return runner_contract_digest()


def contract_mismatch_reason(
    *,
    image_digest: str,
    image_contract: str | None,
    worker_contract: str | None,
    source_commit: str | None,
    built_at: str | None,
    configured_reference: str | None = None,
    reference_setting: str | None = None,
) -> str | None:
    """Describe the toolchain refusal; launches prepare a replacement automatically."""
    # Reference arguments stay accepted for callers that deploy independently.
    if worker_contract is None or image_contract == worker_contract:
        return None
    found = (
        "predates per-job runner code"
        if image_contract is None
        else f"has contract {image_contract}"
    )
    return (
        f"runner_image_behind_contract: {image_digest} {found} (commit "
        f"{source_commit or 'unknown'}, built {built_at or 'unknown'}), "
        f"worker wants {worker_contract}; "
        "a compatible runner image is required"
    )


__all__ = [
    "HARBOR_COMMIT_LABEL",
    "READINESS_CACHE_TTL_SECONDS",
    "BOOTSTRAP_LABEL",
    "REQUIREMENTS_LABEL",
    "RECIPE_LABEL",
    "recipe_ingredient",
    "hosted_metadata",
    "contract_digest",
    "contract_mismatch_reason",
    "bootstrap_ingredient",
    "harbor_commit_ingredient",
    "image_contract_digest",
    "CheckoutSourceUnavailable",
    "repo_root",
    "source_commit",
    "describe_export_failure",
    "requirements_ingredient",
    "runner_contract_digest",
    "checkout_snapshot",
    "pinned_contract",
    "worker_runner_contract_digest",
]
