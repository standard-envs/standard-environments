"""Shared review refusal and byte limits without service dependencies."""

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_COHORT_BYTES = 128 * 1024 * 1024


class ReviewArtifactError(ValueError):
    """A named refusal distinguishing publication delays from invalid evidence."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the safe public reason separate from its machine-readable code."""
        super().__init__(message)
        self.code = code
