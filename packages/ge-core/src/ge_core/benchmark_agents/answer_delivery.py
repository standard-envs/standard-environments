"""Deliver opt-in final text through Harbor's environment boundary."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path, PurePosixPath

from harbor.environments.base import BaseEnvironment

ANSWER_DELIVERY_TIMEOUT_SECONDS = 60


def validate_answer_path(value: str | None) -> str | None:
    """Validate an explicit absolute POSIX destination for answer delivery."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("final_answer_path must be a string or None")
    if not value:
        raise ValueError("final_answer_path must not be empty")
    path = PurePosixPath(value)
    has_traversal = any(segment in {".", ".."} for segment in value.split("/"))
    if (
        not path.is_absolute()
        or path.parent == path
        or has_traversal
        or "\0" in value
        or "\\" in value
        or value.endswith("/")
    ):
        raise ValueError(
            "final_answer_path must be a non-root absolute POSIX file path"
        )
    return value


async def deliver_answer(
    environment: BaseEnvironment,
    answer: str,
    destination: str | None,
    *,
    logs_dir: Path,
) -> None:
    """Upload exact nonblank text through one bounded Harbor file operation."""
    destination = validate_answer_path(destination)
    if destination is None:
        return
    if not isinstance(answer, str):
        raise TypeError("answer must be text")
    if not answer.strip():
        raise ValueError("Configured answer delivery has no text artifact")

    logs_dir.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    primary: BaseException | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=logs_dir,
            prefix=".answer-",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            output.write(answer.encode("utf-8"))
        async with asyncio.timeout(ANSWER_DELIVERY_TIMEOUT_SECONDS):
            await environment.upload_file(temporary, destination)
    except BaseException as error:
        primary = error
        raise
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                if primary is None:
                    raise
                primary.add_note(
                    f"Answer temporary cleanup also failed: {cleanup_error!r}"
                )
