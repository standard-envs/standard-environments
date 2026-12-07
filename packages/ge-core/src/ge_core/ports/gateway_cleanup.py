"""Versions carried between the gateway cleanup workflow and its activity."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

#: `secret` names one vault ref a row gave up as its `row_id`; `vault`, every ref.
CleanupKind = Literal["job", "route", "login", "context", "secret", "vault"]


@dataclass(frozen=True)
class CleanupVersion:
    """One cleanup target marked by its persisted row and nonsecret generation."""

    kind: CleanupKind
    row_id: str
    gateway_id: str | None = None
    token_fingerprint: str | None = None
    generation_at: datetime | None = None


#: The target that checks every secret in the vault.
VAULT = CleanupVersion("vault", "")


@dataclass(frozen=True)
class CleanupRequest:
    """Refusals still waiting, refusals due now, and whether to scan new work."""

    held: list[CleanupVersion] = field(default_factory=list)
    due: list[CleanupVersion] = field(default_factory=list)
    include_new: bool = True


@dataclass(frozen=True)
class CleanupResult:
    """New refusals and requested holds that still need cleanup."""

    refused: list[CleanupVersion] = field(default_factory=list)
    retained: list[CleanupVersion] = field(default_factory=list)
    completed: int = 0
