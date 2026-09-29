"""Deterministic ge authoring scaffold over Harbor's pinned task contract.

The CLI and API both consume this byte model.  Keeping one renderer matters:
the first API revision must be the same bundle a contributor gets from
``ge task init``, including modes, canary, task identity, and RewardKit layout.

This is a deliberately small supported subset of Harbor 0.22.0's single-step
template.  It omits Harbor's default pytest stub because ge tasks use RewardKit
as their sole verifier entry point; shipping both makes the authoring contract
ambiguous.  A Harbor pin change fails closed until this snapshot is reviewed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import NAMESPACE_URL, uuid5

from ge_core.harbor.pin import harbor_pin, pinned_harbor_version
from ge_core.harbor.task_instruction import declared_instruction_paths

#: The Harbor *version* a scaffolded task targets. A real version string,
#: because it is also what `harbor_dataset_curate` records as
#: `HarborRecord(version=...)`; the fork builds 0.22.0 like upstream does.
SUPPORTED_HARBOR_VERSION = "0.22.0"

#: Reviewed against the agent-only Harbor patch; task contracts are unchanged.
#: Review evidence: okf/datasets/harbor-task-shape.md.
SUPPORTED_HARBOR_PIN = "git+104d81c8e098"
HARBOR_SCHEMA_VERSION = "1.4"
DEFAULT_AGENT_IMAGE = "ge-minimal:0.1.0"
DEFAULT_VERIFIER_IMAGE = "ge-verifier:0.4.0"

_IDENTITY = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9][a-zA-Z0-9._-]*$")
_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_HARBOR_CANARY = re.compile(
    rf"^\s*(?:<!--\s*|#\s*)?harbor-canary\s+GUID\s+{_GUID}(?:\s*-->)?\s*$",
    re.MULTILINE,
)
_LEGACY_CANARY = re.compile(
    rf"^\s*(?:<!--\s*|#\s*)?BENCHMARK DATA SHOULD NEVER APPEAR IN TRAINING "
    rf"CORPORA(?:\.\s+t-bench-canary\s+GUID\s+(?:[0-9a-fA-F]{{8}}|{_GUID}))?"
    r"(?:\s*-->)?\s*$",
    re.MULTILINE,
)


@dataclass(frozen=True, slots=True)
class ScaffoldFile:
    path: str
    data: bytes
    mode: int = 0o644


@dataclass(frozen=True, slots=True)
class TaskScaffold:
    org: str
    name: str
    harbor_version: str
    directories: tuple[str, ...]
    files: tuple[ScaffoldFile, ...]

    @property
    def qualified_name(self) -> str:
        return f"{self.org}/{self.name}"


def _utf8(text: str) -> bytes:
    return text.encode("utf-8")


def _task_toml(
    qualified_name: str,
    description: str,
    *,
    shared_verifier: bool,
    no_network: bool,
) -> str:
    # A separate verifier has its own baseline below.  In shared mode the
    # verifier inherits the agent environment, so only then does this flag
    # belong on the task's main environment.
    network_mode = "no-network" if shared_verifier and no_network else "public"
    document = f'''schema_version = "{HARBOR_SCHEMA_VERSION}"
artifacts = [{{ source = "/app/output.txt" }}]

[task]
name = {json.dumps(qualified_name, ensure_ascii=False)}
version = "1.0.0"
description = {json.dumps(description, ensure_ascii=False)}
authors = []
keywords = []

[metadata]

[verifier]
timeout_sec = 600.0
collect = []

[verifier.env]

[agent]
timeout_sec = 600.0

[environment]
docker_image = "{DEFAULT_AGENT_IMAGE}"
network_mode = "{network_mode}"
build_timeout_sec = 600.0
os = "linux"
mcp_servers = []

[environment.env]

[solution.env]

# --- ge profile (SPEC 3.2) ---------------------------------------
# Vanilla Harbor ignores this table, so the task stays runnable by
# stock `harbor run`.
[ge]
profile_version = "1"
review_state = "draft"
'''
    if shared_verifier:
        return document
    verifier_network = (
        "# Linux-only enforcement; the verifier image is already zero-install.\n"
        'network_mode = "no-network"\n'
        if no_network
        else ""
    )
    return (
        document
        + "\n"
        + "# Harbor builds this separate verifier from tests/.\n"
        + "[verifier.environment]\n"
        + verifier_network
    )


def build_task_scaffold(
    *,
    org: str,
    name: str,
    description: str = "",
    verifier_image: str = DEFAULT_VERIFIER_IMAGE,
    shared_verifier: bool = False,
    no_network: bool = False,
) -> TaskScaffold:
    """Render one immutable scaffold without touching disk or global state."""
    qualified_name = f"{org}/{name}"
    if not _IDENTITY.fullmatch(qualified_name) or ".." in qualified_name:
        raise ValueError(
            "task identity must be Harbor's org/name shape using letters, digits, "
            "hyphens, underscores, and dots, without '..'"
        )
    if not isinstance(description, str):
        raise ValueError("task description must be text")
    if (
        not verifier_image
        or "\n" in verifier_image
        or "\r" in verifier_image
        or verifier_image.endswith(":latest")
        or ":" not in verifier_image
    ):
        raise ValueError("verifier image must be a pinned, single-line image tag")

    # Two questions, deliberately asked separately.
    #
    # The gate asks whether the DECLARED pin is the one this scaffold snapshot
    # was reviewed against. It compares the pin stamp rather than a version,
    # because a fork commit and its upstream base report the same version -- a
    # version comparison would wave a fork bump straight through the review it
    # exists to force.
    declared = harbor_pin().stamp
    if declared != SUPPORTED_HARBOR_PIN:
        raise RuntimeError(
            f"task scaffold was reviewed against Harbor pin "
            f"{SUPPORTED_HARBOR_PIN}, but ge-core pins {declared}; review the "
            "scaffold before creating tasks"
        )
    # The stamp asks which Harbor *release* the task targets, and reads the
    # installed distribution -- so an environment without Harbor fails loudly
    # here rather than producing a task that names a Harbor nobody verified.
    pin = pinned_harbor_version()

    canary_guid = str(
        uuid5(
            NAMESPACE_URL,
            f"general-environments:harbor:{pin}:{qualified_name}",
        )
    )
    files = [
        ScaffoldFile(
            ".gitignore",
            _utf8(
                "# Git\n.git/\n\n# OS\n.DS_Store\n\n# Python\n__pycache__/\n"
                "*.pyc\n*.egg-info/\n.venv/\n.ruff_cache/\n.mypy_cache/\n"
                ".pytest_cache/\n\n# Node\nnode_modules/\n\n# Secrets\n.env\n\n"
                "# Harbor\ndist.tar.gz\n"
            ),
        ),
        ScaffoldFile("README.md", _utf8(f"# {qualified_name}\n")),
        ScaffoldFile(
            "instruction.md",
            _utf8(f"<!-- harbor-canary GUID {canary_guid} -->\n"),
        ),
        ScaffoldFile(
            "solution/solve.sh",
            _utf8(
                "#!/bin/bash\n"
                + "\n# Replace this smoke-test solution as you author the task.\n"
                + "echo done > /app/output.txt\n"
            ),
            0o755,
        ),
        ScaffoldFile(
            "task.toml",
            _utf8(
                _task_toml(
                    qualified_name,
                    description,
                    shared_verifier=shared_verifier,
                    no_network=no_network,
                )
            ),
        ),
        ScaffoldFile(
            "tests/criteria.py",
            _utf8(
                '"""Programmatic RewardKit criteria for this task."""\n\n'
                "import ge_criteria  # noqa: F401 -- registers domain criteria\n"
                "import rewardkit as rk\n\n"
                "# Replace or extend this with the criterion your task grades.\n"
                'rk.file_exists("output.txt")\n'
            ),
        ),
        ScaffoldFile(
            "tests/test.sh",
            _utf8(
                "#!/bin/bash\n"
                "# ge-rewardkit and ge-criteria are preinstalled in the pinned image.\n"
                "exec ge-rewardkit /tests\n"
            ),
            0o755,
        ),
    ]
    if not shared_verifier:
        files.append(
            ScaffoldFile(
                "tests/Dockerfile",
                _utf8(
                    "# Harbor builds the verifier container from tests/.\n"
                    f"FROM {verifier_image}\n"
                    "COPY . /tests\n"
                ),
            )
        )
    return TaskScaffold(
        org=org,
        name=name,
        # The Harbor version the task targets: a release, read from the
        # installed distribution rather than restated.
        harbor_version=pin,
        # Harbor's Task.is_valid_dir requires this directory even when
        # [environment].docker_image selects a prebuilt, certified image. It is
        # intentionally empty: ticket 113 makes the selected image/build spec,
        # not a contributor-owned Dockerfile, the environment source of truth.
        directories=("environment",),
        files=tuple(sorted(files, key=lambda file: file.path)),
    )


_CANARY_FILE_BYTES = 2 * 1024 * 1024
_CANARY_TOTAL_BYTES = 8 * 1024 * 1024


def instruction_has_canary(root: Path) -> bool:
    """Canary in any instruction Harbor runs; capped per file and in total."""
    seen: set[tuple[int, int]] = set()
    budget = _CANARY_TOTAL_BYTES
    for path in declared_instruction_paths(Path(root)):
        if path is None:
            continue
        info = path.stat()
        if (info.st_dev, info.st_ino) in seen:
            continue
        seen.add((info.st_dev, info.st_ino))
        if budget <= 0:
            return False
        limit = min(_CANARY_FILE_BYTES, budget)
        with path.open("rb") as handle:
            raw = handle.read(limit + 1)
        budget -= min(len(raw), limit)
        # Finding shown invalid: a file with no newline inside the cap has an
        # unterminated first line that cannot be checked, so it counts as no
        # canary; truncating at the cap instead would accept a cut line.
        if len(raw) > limit:
            raw = raw[: raw.rfind(b"\n") + 1]
        text = raw.decode("utf-8", errors="replace")
        if _HARBOR_CANARY.search(text) or _LEGACY_CANARY.search(text):
            return True
    return False


def write_task_scaffold(scaffold: TaskScaffold, target: Path) -> None:
    """Write into a newly created target; never merge with an old task."""
    target = Path(target)
    target.mkdir(parents=True, exist_ok=False)
    for directory in scaffold.directories:
        relative = PurePosixPath(directory)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError(f"unsafe scaffold directory: {directory!r}")
        target.joinpath(*relative.parts).mkdir(parents=True, exist_ok=True)
    for file in scaffold.files:
        relative = PurePosixPath(file.path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"unsafe scaffold path: {file.path!r}")
        path = target.joinpath(*relative.parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(file.data)
        path.chmod(file.mode)


__all__ = [
    "DEFAULT_AGENT_IMAGE",
    "DEFAULT_VERIFIER_IMAGE",
    "SUPPORTED_HARBOR_PIN",
    "SUPPORTED_HARBOR_VERSION",
    "ScaffoldFile",
    "TaskScaffold",
    "build_task_scaffold",
    "instruction_has_canary",
    "write_task_scaffold",
]
