"""Credential-safe serialization for verifier-owned output files.

The verifier image installs the same ge-core build as the platform, so this
module delegates provider/JWT, keyed JSON, and composite rules to the single
authoritative scrubber. Exact values enter through a small provider-specific
environment allowlist or a mode-0600 JSON file named by
``GE_REWARDKIT_REDACTION_FILE``.
The file environment key intentionally avoids TOKEN/AUTH/SECRET: Harbor treats
values under those names as secrets and a short path would corrupt every
matching artifact substring.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ge_cli_core.scrubber import Scrubber, is_sensitive_key, scrub, scrub_keyed_value

REDACTION_FILE_ENV = "GE_REWARDKIT_REDACTION_FILE"
MIN_CREDENTIAL_LENGTH = 8
MIN_DISTINCT_CHARACTERS = 5
_MAX_REDACTION_FILE_BYTES = 1024 * 1024
_PROVIDER_VALUE_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_AUTH_JSON",
    "CODEX_AUTH_JSON_B64",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
)


def _safe_exact_value(value: str) -> bool:
    return (
        len(value) >= MIN_CREDENTIAL_LENGTH
        and len(set(value)) >= MIN_DISTINCT_CHARACTERS
    )


def scrub_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Delegate text policy to the same implementation used at API ingest."""
    return scrub(text, secrets)


def scrub_value(
    value: Any, secrets: Iterable[str] = (), *, key: str | None = None
) -> Any:
    """Recursively scrub with ge-core's exact/keyed/composite semantics."""
    scrubber = Scrubber(secrets)

    def walk(item: Any, containing_key: str | None = None) -> Any:
        marker = scrubber.scrub_composite(item)
        if marker is not None:
            return marker
        if isinstance(item, str):
            if containing_key is not None:
                item = scrub_keyed_value(containing_key, item)
            return scrubber(item)
        if isinstance(item, dict):
            keyed_context = containing_key is not None and is_sensitive_key(
                containing_key
            )
            return {
                item_key: walk(
                    child,
                    containing_key if keyed_context else item_key,
                )
                for item_key, child in item.items()
            }
        if isinstance(item, list):
            return [walk(child, containing_key) for child in item]
        return item

    return walk(value, key)


def _read_redaction_payload(source: Path) -> Any:
    """Read one bounded owner-private file through its validated descriptor."""
    descriptor = -1
    try:
        no_follow = getattr(os, "O_NOFOLLOW", None)
        if no_follow is None:
            raise ValueError("verifier redaction source cannot be opened safely")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | no_follow
        try:
            descriptor = os.open(source, flags)
        except OSError as exc:
            raise ValueError(
                "verifier redaction source must be a readable regular file"
            ) from exc

        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(
                "verifier redaction source must be a readable regular file"
            )
        if metadata.st_uid != os.getuid():
            raise PermissionError(
                "verifier redaction source must be owned by the current user"
            )
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise PermissionError("verifier redaction source must have mode 0600")
        if metadata.st_size > _MAX_REDACTION_FILE_BYTES:
            raise ValueError("verifier redaction source is too large")

        try:
            current = source.lstat()
        except OSError as exc:
            raise ValueError("verifier redaction source changed while opening") from exc
        if (current.st_dev, current.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise ValueError("verifier redaction source changed while opening")

        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            encoded = stream.read(_MAX_REDACTION_FILE_BYTES + 1)
        if len(encoded) > _MAX_REDACTION_FILE_BYTES:
            raise ValueError("verifier redaction source is too large")
        try:
            return json.loads(encoded)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("verifier redaction source is not valid JSON") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def load_redaction_values(path: str | Path | None = None) -> tuple[str, ...]:
    """Load safe exact provider values without ever echoing them.

    This deliberately does not scan arbitrary ``*TOKEN*``/``*AUTH*`` keys:
    short control values such as ``CLAUDE_FORCE_OAUTH=true`` must never become
    global substring replacements.
    """
    values = [
        value
        for key in _PROVIDER_VALUE_KEYS
        if (value := os.environ.get(key)) and _safe_exact_value(value)
    ]
    configured = str(path) if path is not None else os.environ.get(REDACTION_FILE_ENV)
    if not configured:
        return tuple(dict.fromkeys(values))
    source = Path(configured)
    payload = _read_redaction_payload(source)
    if not isinstance(payload, list) or not all(
        isinstance(item, str) for item in payload
    ):
        raise ValueError("verifier redaction source must be a JSON array of strings")
    if any(not _safe_exact_value(item) for item in payload):
        raise ValueError(
            "verifier redaction values must be safe credential-shaped strings"
        )
    return tuple(dict.fromkeys([*values, *payload]))
