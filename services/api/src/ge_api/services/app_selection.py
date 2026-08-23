"""Pure planning for bundle-native catalog app selection.

The planner has no database, storage, queue, or authorization dependencies.  It
accepts already-verified catalog components and a certified base contract, then
returns the exact ``task.toml`` bytes and content-addressed image build spec.
"""

from __future__ import annotations

import base64
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ge_api.services.image_spec import (
    BuildSpec,
    ResolvedMcp,
    directory_digest,
    resolve_catalog_component,
)

APP_SELECTION_BASE_MARKER = "# ge-app-selection-base-v1:"
_SECTION = re.compile(r"^\s*(\[\[?[^]]+]]?)\s*(?:#.*)?$")
_EMPTY_COLLECT = re.compile(r"^\s*collect\s*=\s*\[\s*]\s*(?:#.*)?$")
_EMPTY_MCP_SERVERS = re.compile(r"^\s*mcp_servers\s*=\s*\[\s*]\s*(?:#.*)?$")
_ARTIFACTS_ASSIGNMENT = re.compile(r"^\s*artifacts\s*=")


@dataclass(frozen=True, slots=True)
class AppSelectionBase:
    reference: str
    digest: str
    stage: str
    mcp: str
    collect: str
    advertised_mcp_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AppSelectionItem:
    slug: str
    version: str
    component_root: Path
    component_digest: str
    resolved_mcp: ResolvedMcp
    state_dump_command: str | None = None
    state_dump_path: str | None = None

    @classmethod
    def from_catalog(
        cls,
        *,
        slug: str,
        version: str,
        component_root: Path,
        component_digest: str,
        state_dump_command: str | None = None,
        state_dump_path: str | None = None,
    ) -> AppSelectionItem:
        component_root = Path(component_root)
        actual_digest = directory_digest(component_root)
        if actual_digest != component_digest:
            raise ValueError(
                f"catalog component {slug!r} does not match its reviewed content digest"
            )
        if (state_dump_command is None) != (state_dump_path is None):
            raise ValueError(
                f"stateful app {slug!r} must declare both a state dump command and path"
            )
        if state_dump_path is not None and (
            state_dump_command is None
            or not state_dump_path.strip()
            or state_dump_path not in state_dump_command
        ):
            raise ValueError(
                f"stateful app {slug!r} state dump command must reference "
                "its state dump path"
            )
        resolved = resolve_catalog_component(
            slug,
            catalog_root=component_root.parent,
            version=version,
        )
        if state_dump_path is not None and not any(
            state_dump_path == root.rstrip("/")
            or state_dump_path.startswith(root.rstrip("/") + "/")
            for root in resolved.roots
            if root.rstrip("/")
        ):
            raise ValueError(
                f"stateful app {slug!r} state dump path is outside its collected roots"
            )
        return cls(
            slug=slug,
            version=version,
            component_root=component_root,
            component_digest=component_digest,
            resolved_mcp=resolved,
            state_dump_command=state_dump_command,
            state_dump_path=state_dump_path,
        )


@dataclass(frozen=True, slots=True)
class AppSelectionPlan:
    task_toml: bytes
    build_spec: BuildSpec
    app_slugs: tuple[str, ...]


def restore_app_selection_base(task_toml: bytes) -> bytes:
    """Return the pre-selection bytes embedded in a generated TOML comment."""
    try:
        text = task_toml.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("task.toml must be UTF-8") from exc
    marker = next(
        (
            line
            for line in text.splitlines()
            if line.startswith(APP_SELECTION_BASE_MARKER)
        ),
        None,
    )
    if marker is None:
        return task_toml
    encoded = marker.removeprefix(APP_SELECTION_BASE_MARKER)
    try:
        restored = base64.b64decode(encoded, validate=True)
        current_document = tomllib.loads(text)
        restored_document = tomllib.loads(restored.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("generated app-selection base marker is invalid") from exc
    current_task = current_document.get("task")
    restored_task = restored_document.get("task")
    current_name = current_task.get("name") if isinstance(current_task, dict) else None
    restored_name = (
        restored_task.get("name") if isinstance(restored_task, dict) else None
    )
    if current_name != restored_name:
        raise ValueError("generated app-selection base marker changed task identity")
    return restored


def _quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _array(values: tuple[str, ...]) -> str:
    return "[" + ", ".join(_quoted(value) for value in values) + "]"


def _validate_selector_base(document: dict, source: str) -> None:
    if '"""' in source or "'''" in source:
        raise ValueError(
            "task.toml is not selector-ready: multiline strings are unsupported"
        )
    environment = document.get("environment")
    if environment is not None and not isinstance(environment, dict):
        raise ValueError("task.toml environment must be a table")
    if isinstance(environment, dict):
        declared = environment.get("mcp_servers", [])
        if declared:
            raise ValueError(
                "task.toml is not selector-ready: remove existing MCP server "
                "declarations"
            )
        if "healthcheck" in environment:
            raise ValueError(
                "task.toml is not selector-ready: remove the existing healthcheck"
            )
        if "mcp_servers" in environment and not any(
            _EMPTY_MCP_SERVERS.match(line) for line in source.splitlines()
        ):
            raise ValueError(
                "task.toml is not selector-ready: format mcp_servers as an empty array"
            )

    verifier = document.get("verifier")
    if verifier is not None and not isinstance(verifier, dict):
        raise ValueError("task.toml verifier must be a table")
    if isinstance(verifier, dict) and "collect" in verifier:
        if verifier["collect"] != []:
            raise ValueError(
                "task.toml is not selector-ready: remove existing collect commands"
            )
        if not any(_EMPTY_COLLECT.match(line) for line in source.splitlines()):
            raise ValueError(
                "task.toml is not selector-ready: format collect as an empty array"
            )

    if "artifacts" in document:
        artifact_lines = [
            line for line in source.splitlines() if _ARTIFACTS_ASSIGNMENT.match(line)
        ]
        if len(artifact_lines) != 1:
            raise ValueError(
                "task.toml is not selector-ready: artifacts must use one "
                "assignment line"
            )
        try:
            parsed_line = tomllib.loads(artifact_lines[0])
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(
                "task.toml is not selector-ready: artifacts must use one "
                "assignment line"
            ) from exc
        if "artifacts" not in parsed_line:
            raise ValueError(
                "task.toml is not selector-ready: artifacts must use one "
                "assignment line"
            )


def _render_task_toml(
    base_bytes: bytes,
    base: AppSelectionBase,
    items: tuple[AppSelectionItem, ...],
    spec: BuildSpec,
) -> bytes:
    try:
        source = base_bytes.decode("utf-8")
        tomllib.loads(source)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("task.toml must be valid UTF-8 TOML") from exc

    output: list[str] = []
    section = ""
    saw_artifacts = False
    saw_environment = False
    saw_docker_image = False
    inserted_app_slugs = False

    def close_section() -> None:
        nonlocal inserted_app_slugs
        if section == "[environment]" and not saw_docker_image:
            output.append(f"docker_image = {_quoted(spec.tag)}")
        if section == "[ge]" and not inserted_app_slugs:
            output.append(f"app_slugs = {_array(tuple(item.slug for item in items))}")
            inserted_app_slugs = True

    for line in source.splitlines():
        match = _SECTION.match(line)
        if match:
            close_section()
            section = match.group(1)
            if section == "[environment]":
                saw_environment = True
            output.append(line)
            continue
        stripped = line.strip()
        if not section and stripped.startswith("artifacts") and "=" in stripped:
            output.append('artifacts = ["/tmp/ge_final.tar.gz"]')
            saw_artifacts = True
            continue
        if section == "[verifier]" and _EMPTY_COLLECT.match(line):
            continue
        if section == "[environment]":
            if stripped.startswith("docker_image") and "=" in stripped:
                output.append(f"docker_image = {_quoted(spec.tag)}")
                saw_docker_image = True
                continue
            if _EMPTY_MCP_SERVERS.match(line):
                continue
        if section == "[ge]" and stripped.startswith("app_slugs") and "=" in stripped:
            output.append(f"app_slugs = {_array(tuple(item.slug for item in items))}")
            inserted_app_slugs = True
            continue
        output.append(line)
    close_section()

    if not saw_artifacts:
        output.insert(0, 'artifacts = ["/tmp/ge_final.tar.gz"]')
    if not saw_environment:
        output.extend(["", "[environment]", f"docker_image = {_quoted(spec.tag)}"])
    if not inserted_app_slugs:
        output.extend(
            ["", "[ge]", f"app_slugs = {_array(tuple(item.slug for item in items))}"]
        )

    output.append("")
    for item in items:
        if item.state_dump_command:
            output.extend(
                [
                    "[[verifier.collect]]",
                    'service = "main"',
                    f"command = {_quoted(item.state_dump_command)}",
                    "timeout_sec = 300.0",
                    "",
                ]
            )
    output.extend(
        [
            "[[verifier.collect]]",
            'service = "main"',
            f"command = {_quoted(base.collect)}",
            "timeout_sec = 300.0",
            "",
            "[environment.healthcheck]",
            f"command = {_quoted(base.stage)}",
            "interval_sec = 2.0",
            "timeout_sec = 60.0",
            "retries = 30",
            "start_period_sec = 1.0",
            "",
        ]
    )
    for item in items:
        output.extend(
            [
                "[[environment.mcp_servers]]",
                f"name = {_quoted(item.resolved_mcp.name)}",
                'transport = "stdio"',
                f"command = {_quoted(base.mcp)}",
                f"args = [{_quoted(item.resolved_mcp.name)}]",
                "",
            ]
        )
    output.append(
        APP_SELECTION_BASE_MARKER + base64.b64encode(base_bytes).decode("ascii")
    )
    rendered = ("\n".join(output).rstrip() + "\n").encode("utf-8")
    try:
        tomllib.loads(rendered.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - renderer invariant
        raise ValueError(f"generated invalid task.toml: {exc}") from exc
    return rendered


def plan_app_selection(
    task_toml: bytes,
    base: AppSelectionBase,
    items: tuple[AppSelectionItem, ...],
) -> AppSelectionPlan:
    """Plan one deterministic selection without performing any side effects."""
    original = restore_app_selection_base(task_toml)
    try:
        source = original.decode("utf-8")
        document = tomllib.loads(source)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("task.toml must be valid UTF-8 TOML") from exc
    _validate_selector_base(document, source)

    ordered = tuple(sorted(items, key=lambda item: (item.resolved_mcp.name, item.slug)))
    slugs = tuple(item.slug for item in ordered)
    if len(set(slugs)) != len(slugs):
        raise ValueError("an app is selected twice")
    names = tuple(item.resolved_mcp.name for item in ordered)
    if len(set(names)) != len(names):
        raise ValueError("selected apps collide on an MCP server name")

    environment = document.get("environment", {})
    declared = (
        environment.get("mcp_servers", []) if isinstance(environment, dict) else []
    )
    declared_names = {
        row.get("name")
        for row in declared
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }
    advertised = set(base.advertised_mcp_names).union(declared_names)
    collision = next((name for name in names if name in advertised), None)
    if collision:
        raise ValueError(f"base image already advertises MCP server {collision!r}")

    mcps = tuple(item.resolved_mcp for item in ordered)
    packages = tuple(sorted(set().union(*(set(mcp.system_packages) for mcp in mcps))))
    spec = BuildSpec(
        base_reference=base.reference,
        base_digest=base.digest,
        mcps=mcps,
        system_packages=packages,
    )
    return AppSelectionPlan(
        task_toml=_render_task_toml(original, base, ordered, spec),
        build_spec=spec,
        app_slugs=slugs,
    )
