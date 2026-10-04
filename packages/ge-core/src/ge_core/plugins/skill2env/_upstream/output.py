# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Publish public tasks and retain private creator state."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import string
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any

from .axes import AxisPreference
from .models import CreatorResult


def write_creator_state(
    state_dir: Path,
    *,
    task_name: str,
    result: CreatorResult,
    transcript: str,
    prompt: str,
    axes: AxisPreference | None = None,
) -> Path:
    """Persist private creator outputs outside the publishable task tree."""
    attempt = state_dir / "attempts" / task_name
    attempt.mkdir(parents=True, exist_ok=True)
    _write_json(attempt / "creator-result.json", result.to_dict())
    if axes is not None:
        _write_json(attempt / "axes.json", axes.to_dict())
    (attempt / "creator-transcript.jsonl").write_text(transcript, encoding="utf-8")
    (attempt / "creator-prompt.md").write_text(prompt + "\n", encoding="utf-8")
    return attempt


def publish_task(*, candidate: Path, output_dir: Path, task_name: str) -> Path:
    """Atomically copy a checked candidate into the corpus."""
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / task_name
    staging = output_dir / f".{task_name}.tmp"
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"task already exists: {destination}")
    if staging.exists():
        shutil.rmtree(staging)
    try:
        shutil.copytree(candidate, staging, symlinks=True)
        staging.rename(destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return destination


def write_corpus_manifest(output_dir: Path, attempts: Iterable[dict[str, Any]]) -> Path:
    """Write the one compact public manifest for this corpus root."""
    root = output_dir.expanduser().absolute()
    entries = []
    for raw in attempts:
        entry = {
            key: raw.get(key)
            for key in (
                "task_name",
                "variant",
                "status",
                "reason_code",
                "path",
                "digest",
                "axes",
            )
        }
        path = raw.get("path")
        if isinstance(path, str) and path:
            candidate = Path(path).expanduser().resolve()
            try:
                entry["path"] = candidate.relative_to(root).as_posix()
            except ValueError:
                entry["path"] = None
        entries.append(entry)
    path = root / "_corpus_manifest.json"
    write_json_atomic(
        path, {"schema_version": "1.0", "attempts": entries}, ensure_ascii=False
    )
    return path


def write_json_atomic(path: Path, value: Any, *, ensure_ascii: bool = True) -> None:
    """Replace JSON through a nonfollowing parent and an exclusive sibling inode."""
    path = path.expanduser().absolute()
    root = path.parent
    descriptor = os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY)
    temporary = f".corpus-{secrets.token_hex(16)}.tmp"
    try:
        for part in root.parts[1:]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            os.close(descriptor)
            descriptor = child
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o644,
            dir_fd=descriptor,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                value,
                handle,
                indent=2,
                ensure_ascii=ensure_ascii,
                sort_keys=True,
            )
            handle.write("\n")
        os.replace(temporary, path.name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=descriptor)
        os.close(descriptor)


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    """Append a sorted JSON record to the private run evidence stream."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def safe_name(value: str) -> str:
    """Normalize a skill path or identifier for a lowercase corpus key."""
    normalized = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-") or "skill"
    if len(normalized) > 100:
        normalized = (
            normalized[:80] + "-" + hashlib.sha256(value.encode()).hexdigest()[:16]
        )
    return normalized


def format_task_name(skill_id: str) -> str:
    """Return a unique task directory / package short name for a Skill."""
    suffix = "".join(
        secrets.choice(string.ascii_lowercase + string.digits) for _ in range(8)
    )
    return f"task_{safe_name(skill_id)}_{suffix}"


def _write_json(path: Path, value: Any) -> None:
    """Write formatted UTF-8 JSON after creating its parent directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
