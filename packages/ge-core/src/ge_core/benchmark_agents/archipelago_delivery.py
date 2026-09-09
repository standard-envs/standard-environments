"""Opt-in delivery of a native console answer to a converted task's file.
Never replace a nonempty agent-authored deliverable or follow a leaf symlink.
"""

import hashlib
import os
import stat
from pathlib import Path

POLICY = "native-final-answer-file-v1"


def validate_final_answer_path(value: str | None) -> None:
    if value is None:
        return
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or "\x00" in value
        or ".." in Path(value).parts
        or not Path(value).name
    ):
        raise ValueError("final_answer_path must be an absolute file path or None")


def deliver_answer(path: str, answer: str | None) -> dict:
    validate_final_answer_path(path)
    descriptor = os.open(
        path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
    )
    with os.fdopen(descriptor, "r+b") as output:
        info = os.fstat(output.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("answer destination must be a regular, unshared file")
        content = output.read(8 * 1024 * 1024 + 1)
        if len(content) > 8 * 1024 * 1024:
            raise ValueError("answer destination exceeds the 8 MiB delivery limit")
        source = "existing_file"
        if not content:
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("native final answer is empty")
            content = answer.encode("utf-8")
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            source = "native_final_answer"
        if not content.decode("utf-8").strip():
            raise ValueError("existing answer destination contains only whitespace")
    return {
        "policy": POLICY,
        "path": path,
        "source": source,
        "bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
