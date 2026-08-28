from __future__ import annotations

from pathlib import PurePosixPath


class AuthoringPathError(ValueError):
    pass


def editable_authoring_path(raw: str) -> str:
    if not raw or "\\" in raw or "\x00" in raw:
        raise AuthoringPathError("bundle path must be a non-empty POSIX path")
    path = PurePosixPath(raw)
    if (
        path.is_absolute()
        or raw != path.as_posix()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise AuthoringPathError(f"unsafe noncanonical bundle path: {raw!r}")
    try:
        encoded = raw.encode("utf-8")
        parts = [part.encode("utf-8") for part in path.parts]
    except UnicodeEncodeError as exc:
        raise AuthoringPathError("bundle path must be valid UTF-8") from exc
    if len(encoded) > 1024 or any(len(part) > 255 for part in parts):
        raise AuthoringPathError("bundle path is too long")
    root = path.parts[0]
    allowed = root in {"environment", "solution", "tests"} or raw in {
        "instruction.md",
        "README.md",
        ".gitignore",
    }
    if root == "steps":
        allowed = len(path.parts) >= 3 and path.parts[1] not in {".", ".."}
    if not allowed or root == ".git":
        raise AuthoringPathError(f"path is not authorable: {raw}")
    return raw
