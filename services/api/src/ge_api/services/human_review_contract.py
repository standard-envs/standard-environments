"""Shared review refusal, safe member names and byte limits without service cycles."""

from pathlib import PurePosixPath

from ge_core.scrubber import scrub

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_COHORT_BYTES = 128 * 1024 * 1024


class ReviewArtifactError(ValueError):
    """A named refusal distinguishing publication delays from invalid evidence."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the safe public reason separate from its machine-readable code."""
        super().__init__(message)
        self.code = code


def review_relative_path(path: str) -> PurePosixPath:
    """Accept one unambiguous relative POSIX name without URL or traversal syntax."""
    parsed = PurePosixPath(path)
    if (
        not path
        or parsed.is_absolute()
        or parsed.as_posix() != path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or any(character in path for character in "\\\x00%:#?\r\n")
        or scrub(path) != path
    ):
        raise ReviewArtifactError(
            "unsafe_path", "Review evidence contains an unsafe path"
        )
    return parsed
