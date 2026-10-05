# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# GE modification: bound line reads and refuse special files before source reads.

"""Load complete Agent Skill directories with stable provenance and no size policy."""

from __future__ import annotations

import codecs
import hashlib
import io
import json
import os
import stat
from pathlib import Path
from typing import Any

import yaml

from ge_core.layer_manifest import EXECUTABLE_MODE, REGULAR_MODE

from ..contracts import MAX_SOURCE_FILES
from .models import ContractError, FileRecord, SkillBundle

MAX_FRONTMATTER_BYTES = 64 * 1024
ENTRY_DOCUMENTS = ("SKILL.md", "AGENTS.md", "skill-card.md")


class BundleError(ContractError):
    """Skill intake refusal carrying a stable pipeline reason code."""

    def __init__(self, code: str, message: str):
        """Retain the intake reason code alongside its user-facing error."""
        super().__init__(message)
        self.code = code


def load_skill_bundle(skill_path: Path) -> SkillBundle:
    """Inventory one directly supplied Agent Skill directory."""
    if skill_path.expanduser().is_symlink():
        raise BundleError(
            "directory_symlink", "source directory links are not supported"
        )
    skill_root = skill_path.expanduser().resolve()
    if not skill_root.is_dir():
        raise BundleError("skill_not_found", f"skill directory not found: {skill_root}")

    entry_document = _find_entry_document(skill_root)
    records: list[FileRecord] = []
    aggregate = hashlib.sha256()

    files, directories = _walk_tree(skill_root)
    for file_path in files:
        relative = file_path.relative_to(skill_root).as_posix()
        link_target = None
        if file_path.is_symlink():
            try:
                resolved = file_path.resolve()
                resolved.relative_to(skill_root)
                link_target = os.readlink(file_path)
            except (OSError, RuntimeError, ValueError) as exc:
                raise BundleError(
                    "symlink_escape", f"unsafe or escaping skill symlink: {relative}"
                ) from exc
        try:
            size, digest, kind, line_count = _inspect_file(file_path)
        except OSError as exc:
            raise BundleError(
                "file_unreadable", f"cannot read {relative}: {exc}"
            ) from exc
        mode = EXECUTABLE_MODE if file_path.stat().st_mode & 0o111 else REGULAR_MODE
        aggregate.update(relative.encode("utf-8"))
        aggregate.update(b"\0")
        aggregate.update(f"{mode:o}\0{link_target or ''}\0".encode())
        aggregate.update(bytes.fromhex(digest))
        records.append(
            FileRecord(relative, size, digest, kind, line_count, mode, link_target)
        )
    for directory in directories:
        aggregate.update(b"\0directory\0" + directory.encode("utf-8") + b"\0")

    entry_rel = entry_document.relative_to(skill_root).as_posix()
    entry_record = next(
        (record for record in records if record.path == entry_rel), None
    )
    if entry_record is None or entry_record.kind != "text":
        raise BundleError(
            "entry_not_text", f"entry document is not UTF-8 text: {entry_rel}"
        )

    try:
        metadata = _parse_frontmatter_file(entry_document)
    except (OSError, UnicodeDecodeError) as exc:
        raise BundleError(
            "entry_not_text", f"cannot read entry document {entry_rel}: {exc}"
        ) from exc
    for field in ("name", "description"):
        if metadata.get(field) is not None and not isinstance(metadata[field], str):
            raise BundleError("invalid_metadata", f"skill {field} must be text")
    skill_id = str(metadata.get("name") or skill_root.name or "skill").strip()
    if not skill_id:
        skill_id = skill_root.name or "skill"
    return SkillBundle(
        id=skill_id,
        provider="local",
        source_path=str(skill_root),
        root=skill_root,
        entry_document=entry_rel,
        name=skill_id,
        description=str(metadata.get("description") or "").strip(),
        license=_normalise_license(metadata.get("license")),
        files=records,
        digest=aggregate.hexdigest(),
        directories=tuple(directories),
    )


def _find_entry_document(root: Path) -> Path:
    """Prefer root entry names before searching nested skill documents."""
    for name in ENTRY_DOCUMENTS:
        candidate = root / name
        if candidate.is_file():
            return candidate
    for name in ENTRY_DOCUMENTS:
        matches = sorted(root.rglob(name))
        if matches:
            return matches[0]
    raise BundleError("entry_missing", f"no supported entry document under {root}")


def _walk_tree(root: Path) -> tuple[list[Path], list[str]]:
    """Inventory regular files and bounded directory paths without following links."""
    paths: list[Path] = []
    directories: list[str] = []
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        kept_dirs: list[str] = []
        for name in sorted(dirs):
            candidate = current_path / name
            if candidate.is_symlink():
                try:
                    candidate.resolve().relative_to(root)
                except (OSError, RuntimeError, ValueError) as exc:
                    relative = candidate.relative_to(root).as_posix()
                    raise BundleError(
                        "symlink_escape",
                        f"unsafe or escaping skill symlink: {relative}",
                    ) from exc
                raise BundleError(
                    "directory_symlink", "source directory links are not supported"
                )
            directories.append(candidate.relative_to(root).as_posix())
            if len(directories) > MAX_SOURCE_FILES:
                raise BundleError(
                    "source_too_large", "skill exceeds directory count limit"
                )
            kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in sorted(files):
            candidate = current_path / name
            try:
                mode = candidate.stat().st_mode
            except OSError as exc:
                raise BundleError(
                    "file_unreadable", f"cannot inspect {candidate.name}"
                ) from exc
            if not stat.S_ISREG(mode):
                raise BundleError(
                    "file_not_regular", f"special source file: {candidate.name}"
                )
            paths.append(candidate)
    return (
        sorted(paths, key=lambda path: path.relative_to(root).as_posix()),
        sorted(directories),
    )


def _inspect_file(path: Path) -> tuple[int, str, str, int]:
    """Hash and classify a file incrementally so large assets need not be buffered."""
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")()
    size = 0
    is_text = True
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise BundleError("file_not_regular", f"special source file: {path.name}")
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            size += len(chunk)
            digest.update(chunk)
            if b"\x00" in chunk:
                is_text = False
            if is_text:
                try:
                    decoder.decode(chunk)
                except UnicodeDecodeError:
                    is_text = False
        if is_text:
            try:
                decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                is_text = False

        line_count = 0
        if is_text:
            last = ""
            handle.seek(0)
            with io.TextIOWrapper(handle, encoding="utf-8", newline=None) as text:
                for text_chunk in iter(lambda: text.read(65536), ""):
                    line_count += text_chunk.count("\n")
                    last = text_chunk[-1]
            if last and last != "\n":
                line_count += 1
    return size, digest.hexdigest(), "text" if is_text else "binary", line_count


def _parse_frontmatter_file(path: Path) -> dict[str, Any]:
    """Read metadata only from a regular source descriptor."""
    lines: list[str] = []
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise BundleError("file_not_regular", f"special source file: {path.name}")
        first = handle.readline(MAX_FRONTMATTER_BYTES + 1)
        if first.strip() != b"---":
            return {}
        remaining = MAX_FRONTMATTER_BYTES
        while True:
            line = handle.readline(remaining + 1)
            if len(line) > remaining:
                raise BundleError(
                    "frontmatter_too_large", "skill frontmatter exceeds 64 KiB"
                )
            if not line:
                return {}
            remaining -= len(line)
            if line.strip() == b"---":
                break
            lines.append(line.decode("utf-8"))
    try:
        text = "".join(lines)
        _check_metadata_yaml(text)
        parsed = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _check_metadata_yaml(text: str) -> None:
    """Refuse aliases and bound metadata event count and depth before construction."""
    nodes = depth = 0
    for nodes, event in enumerate(yaml.parse(text), start=1):
        if isinstance(event, yaml.events.AliasEvent):
            raise BundleError(
                "invalid_metadata", "skill metadata aliases are not supported"
            )
        if isinstance(
            event, (yaml.events.SequenceStartEvent, yaml.events.MappingStartEvent)
        ):
            depth += 1
        elif isinstance(
            event, (yaml.events.SequenceEndEvent, yaml.events.MappingEndEvent)
        ):
            depth -= 1
        if nodes > 2048 or depth > 16:
            raise BundleError(
                "invalid_metadata", "skill metadata exceeds node or depth limit"
            )


def _normalise_license(value: Any) -> str:
    """Normalize missing, textual and structured license metadata for provenance."""
    if value is None:
        return "unknown"
    if isinstance(value, str):
        return value.strip() or "unknown"
    return json.dumps(value, sort_keys=True, ensure_ascii=False)
