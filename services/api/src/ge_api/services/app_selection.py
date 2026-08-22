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

_BASE_MARKER = "# ge-app-selection-base-v1:"
_SECTION = re.compile(r"^\s*(\[\[?[^]]+]]?)\s*(?:#.*)?$")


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

    @classmethod
    def from_catalog(
        cls,
        *,
        slug: str,
        version: str,
        component_root: Path,
        component_digest: str,
        state_dump_command: str | None = None,
    ) -> AppSelectionItem:
        component_root = Path(component_root)
        actual_digest = directory_digest(component_root)
        if actual_digest != component_digest:
            raise ValueError(
                f"catalog component {slug!r} does not match its reviewed content digest"
            )
        resolved = resolve_catalog_component(
            slug,
            catalog_root=component_root.parent,
            version=version,
        )
        return cls(
            slug=slug,
            version=version,
            component_root=component_root,
            component_digest=component_digest,
            resolved_mcp=resolved,
            state_dump_command=state_dump_command,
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
        (line for line in text.splitlines() if line.startswith(_BASE_MARKER)), None
    )
    if marker is None:
        return task_toml
    encoded = marker.removeprefix(_BASE_MARKER)
    try:
        restored = base64.b64decode(encoded, validate=True)
        tomllib.loads(restored.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("generated app-selection base marker is invalid") from exc
    return restored


def _quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _array(values: tuple[str, ...]) -> str:
    return "[" + ", ".join(_quoted(value) for value in values) + "]"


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
            output.append(line)
            continue
        stripped = line.strip()
        if not section and stripped.startswith("artifacts") and "=" in stripped:
            output.append('artifacts = ["/tmp/ge_final.tar.gz"]')
            saw_artifacts = True
            continue
        if section == "[verifier]" and stripped == "collect = []":
            continue
        if section == "[environment]":
            if stripped.startswith("docker_image") and "=" in stripped:
                output.append(f"docker_image = {_quoted(spec.tag)}")
                saw_docker_image = True
                continue
            if stripped == "mcp_servers = []":
                continue
        if section == "[ge]" and stripped.startswith("app_slugs") and "=" in stripped:
            output.append(f"app_slugs = {_array(tuple(item.slug for item in items))}")
            inserted_app_slugs = True
            continue
        output.append(line)
    close_section()

    if not saw_artifacts:
        output.insert(0, 'artifacts = ["/tmp/ge_final.tar.gz"]')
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
    output.append(_BASE_MARKER + base64.b64encode(base_bytes).decode("ascii"))
    rendered = ("\n".join(output).rstrip() + "\n").encode("utf-8")
    try:
        tomllib.loads(rendered.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - renderer invariant
        raise RuntimeError(f"generated invalid task.toml: {exc}") from exc
    return rendered


def plan_app_selection(
    task_toml: bytes,
    base: AppSelectionBase,
    items: tuple[AppSelectionItem, ...],
) -> AppSelectionPlan:
    """Plan one deterministic selection without performing any side effects."""
    original = restore_app_selection_base(task_toml)
    try:
        document = tomllib.loads(original.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("task.toml must be valid UTF-8 TOML") from exc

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
