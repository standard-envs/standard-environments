"""Shared review refusal and safe member names without service cycles."""

from pathlib import PurePosixPath

from ge_cli_core.scrubber import scrub
from ge_core.ports.runner import RunStatus

#: Run outcomes preparation never makes a candidate, whatever artifacts they left;
#: a purged run (`purged_at`) never becomes one either.
NEVER_REVIEWED = frozenset({RunStatus.CANCELLED, RunStatus.FAILED})

#: Reasons a slot carries while its outputs are still being published; any other
#: unavailable reason is final for that run.
WAITING_ARTIFACT_CODES = frozenset(
    {
        "missing_artifacts",
        "incomplete_execution",
        "waiting_for_artifacts",
        "unavailable",
        "unavailable_artifacts",
    }
)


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
