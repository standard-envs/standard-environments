"""One-time import of credentials already on this machine (ticket 101).

**This module exists so that reading `~/.codex/auth.json` at run time can
stop.** Before the vault, the only way to give a trial an OAuth credential was
for the runner to read the operator's home directory -- which works exactly
once, on one laptop, and records provenance that is a guess about whose
credential happened to be there. After the vault there is one consumption path
(`services.credentials.resolve_for_run`) and this is the on-ramp to it: a
migration, not a fallback.

The distinction is worth stating because the code looks the same either way.
An import runs when a human asks, writes rows, and is idempotent; a fallback
runs inside a job, writes nothing, and is invisible. If anything in the run
path ever calls into this module, the vault has been reduced to a cache.

Three sources, each discovered rather than assumed, each skipped with a reason
when absent:

* **Codex** -- `~/.codex/auth.json`. Imported whole, because that is the unit
  Harbor's codex agent consumes (codex.py:1301) and the unit the apex tasks'
  `[verifier.env]` declares as `CODEX_AUTH_JSON_B64`. Splitting out the access
  token would produce something neither consumer accepts.
* **Claude Code** -- the login keychain on macOS (`Claude Code-credentials`),
  or `~/.claude/.credentials.json` elsewhere. Only `claudeAiOauth.accessToken`
  is taken: the blob also holds MCP server tokens for unrelated services, and
  importing those into a vault whose purpose is model credentials would be
  collecting things nobody asked us to hold.
* **Environment variables** -- opt-in only (`--include-env`). Whatever is
  exported in an operator's shell is not obviously theirs to register, and a
  default that swept it up would be surprising in the one direction that
  matters.

Nothing here logs, prints, or returns a secret value. The report carries counts
and fingerprintable metadata, which is what makes it safe to paste into a
ticket.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    CredentialConflict,
    CredentialLimitExceeded,
    register_credential,
)
from ge_core.config import DEFAULT_MAX_CREDENTIALS_PER_USER
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialShapeRejected,
)
from ge_core.ports.secrets import SecretStore
from ge_core.scrubber import (
    CredentialTooShort,
    fingerprint,
    without_stray_whitespace,
)

__all__ = [
    "Discovered",
    "jwt_expiry",
    "ImportOutcome",
    "ImportReport",
    "discover",
    "import_credentials",
]

#: macOS keychain service name Claude Code writes its OAuth bundle under.
CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"
#: Where the same bundle lives when there is no keychain.
CLAUDE_CREDENTIALS_FILE = Path.home() / ".claude" / ".credentials.json"
CODEX_AUTH_FILE = Path.home() / ".codex" / "auth.json"

#: Provider key variables worth sweeping up under `--include-env` (R27: users
#: supply provider keys for LiteLLM alongside their OAuth credentials).
ENV_API_KEYS: tuple[tuple[str, CredentialProvider], ...] = (
    ("ANTHROPIC_API_KEY", CredentialProvider.ANTHROPIC),
    ("OPENAI_API_KEY", CredentialProvider.OPENAI),
    ("GOOGLE_API_KEY", CredentialProvider.GOOGLE),
    ("GEMINI_API_KEY", CredentialProvider.GOOGLE),
)


@dataclass(frozen=True, slots=True)
class Discovered:
    """A credential found on disk, ready to register.

    `secret` is here and nowhere else -- not in `ImportOutcome`, not in
    `ImportReport`, not in anything a caller prints.
    """

    provider: CredentialProvider
    kind: CredentialKind
    label: str
    secret: str
    source: str
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ImportOutcome:
    """What happened to one discovered credential. Safe to print."""

    source: str
    provider: str
    kind: str
    label: str
    status: str  # imported | already-present | refused | skipped
    detail: str = ""
    hint: str = ""


@dataclass(slots=True)
class ImportReport:
    outcomes: list[ImportOutcome] = field(default_factory=list)

    @property
    def imported(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "imported")

    @property
    def refused(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "refused")


def jwt_expiry(token: str) -> datetime | None:
    """The `exp` claim of a JWT, or None if there isn't a readable one.

    **This is what makes a Codex credential's expiry detectable instead of
    silent.** Claude Code's keychain bundle states `expiresAt` outright, so its
    expiry was already recorded; `~/.codex/auth.json` states nothing -- but its
    `access_token` is a JWT, and the `exp` claim inside it is the same fact in a
    less convenient place. Without reading it, a Codex credential imported today
    reads as `unknown` health forever and the first sign of trouble is a run
    dying mid-flight with a vendor authentication error, which looks exactly
    like a task defect.

    The signature is deliberately **not** verified: we are not authenticating
    the token, we are reading a self-declared timestamp to decide what to show a
    user and when to refuse a run. A forged `exp` costs its owner a premature
    refusal on their own credential, which is not an attack anyone runs.

    Everything about the parse is best-effort. A token that is not a JWT, has no
    `exp`, or carries a nonsense one yields None, which means "we do not know" --
    the credential still works and still runs.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1]
    # base64url without padding, which is what JWT uses.
    payload += "=" * (-len(payload) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, TypeError, binascii.Error):
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    if not isinstance(exp, int | float):
        return None
    try:
        return datetime.fromtimestamp(exp, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _keychain_blob() -> str | None:
    """Claude Code's OAuth bundle out of the macOS login keychain.

    Shelled out to `security` rather than linked against a keychain library:
    this runs once, on a laptop, and adding a platform-specific dependency to
    `ge-api` for a one-time import would be a permanent cost for a temporary
    convenience. A missing binary or a locked keychain is a `None`, not a
    crash -- the caller reports "not found" and moves on to the next source.
    """
    if shutil.which("security") is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            ["security", "find-generic-password", "-s", CLAUDE_KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def _claude_blob() -> tuple[str, str] | None:
    """`(blob, source)` for Claude Code's credentials, keychain first."""
    blob = _keychain_blob()
    if blob:
        return blob, f"keychain:{CLAUDE_KEYCHAIN_SERVICE}"
    if CLAUDE_CREDENTIALS_FILE.exists():
        return CLAUDE_CREDENTIALS_FILE.read_text(), str(CLAUDE_CREDENTIALS_FILE)
    return None


def _discover_claude() -> list[Discovered]:
    found = _claude_blob()
    if found is None:
        return []
    blob, source = found
    try:
        parsed = json.loads(blob)
    except ValueError:
        return []
    oauth = parsed.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return []
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        return []

    expires_at = None
    raw_expiry = oauth.get("expiresAt")
    if isinstance(raw_expiry, int | float):
        # Milliseconds since epoch, which is what Claude Code writes.
        expires_at = datetime.fromtimestamp(raw_expiry / 1000, tz=UTC)

    subscription = oauth.get("subscriptionType")
    label = "claude-code subscription"
    if isinstance(subscription, str) and subscription:
        label = f"claude-code ({subscription}) subscription"

    return [
        Discovered(
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            label=label,
            secret=token,
            source=source,
            expires_at=expires_at,
        )
    ]


def _discover_codex() -> list[Discovered]:
    if not CODEX_AUTH_FILE.exists():
        return []
    blob = CODEX_AUTH_FILE.read_text()
    try:
        parsed = json.loads(blob)
    except ValueError:
        return []

    discovered: list[Discovered] = []
    mode = parsed.get("auth_mode")
    tokens = parsed.get("tokens")
    if isinstance(tokens, dict):
        # The file states no expiry, but its access token is a JWT that does.
        # Reading it is the difference between a settings page that can warn and
        # one that reports the failure afterwards.
        access_token = tokens.get("access_token")
        expires_at = jwt_expiry(access_token) if isinstance(access_token, str) else None
        discovered.append(
            Discovered(
                provider=CredentialProvider.OPENAI,
                kind=CredentialKind.OAUTH_SUBSCRIPTION,
                expires_at=expires_at,
                # The whole file, not the access token: that is the unit both
                # Harbor's codex agent and the apex verifier env consume.
                secret=blob,
                label=f"codex auth.json ({mode or 'oauth'})",
                source=str(CODEX_AUTH_FILE),
            )
        )
    api_key = parsed.get("OPENAI_API_KEY")
    if isinstance(api_key, str) and api_key:
        discovered.append(
            Discovered(
                provider=CredentialProvider.OPENAI,
                kind=CredentialKind.API_KEY,
                secret=api_key,
                label="codex auth.json OPENAI_API_KEY",
                source=str(CODEX_AUTH_FILE),
            )
        )
    return discovered


def _discover_env() -> list[Discovered]:
    discovered: list[Discovered] = []
    seen: set[str] = set()
    for name, provider in ENV_API_KEYS:
        value = os.environ.get(name)
        if not value or value in seen:
            continue
        seen.add(value)
        discovered.append(
            Discovered(
                provider=provider,
                kind=CredentialKind.API_KEY,
                secret=value,
                label=f"{name} from the environment",
                source=f"env:{name}",
            )
        )
    return discovered


def discover(*, include_env: bool = False) -> list[Discovered]:
    """Everything importable on this machine, in a stable order, each secret clean."""
    found = [*_discover_claude(), *_discover_codex()]
    if include_env:
        found.extend(_discover_env())
    # A value saved with stray whitespace would not match its old fingerprint here.
    # Left on purpose: production holds no import-created row (checked 2026-11-08)
    # and Codex writes auth.json with no final newline.
    return [
        replace(item, secret=without_stray_whitespace(item.secret)) for item in found
    ]


async def _backfill_expiry(
    session: AsyncSession, candidate: Discovered, *, user_id: str, salt: str
) -> bool:
    """Fill in an expiry we can now read on a credential we already hold.

    Narrow on purpose: it writes only when the row has no `expires_at` and the
    discovered credential does. A re-import of the *same secret* is the only way
    to reach here, and the same secret carries the same expiry, so there is no
    version of this that could disagree with the stored value -- which is what
    makes it safe to do without asking.
    """
    if candidate.expires_at is None:
        return False
    existing = await session.scalar(
        sa.select(UserCredential).where(
            UserCredential.user_id == user_id,
            UserCredential.provider == candidate.provider,
            UserCredential.fingerprint == fingerprint(candidate.secret, salt=salt),
            UserCredential.revoked_at.is_(None),
        )
    )
    if existing is None or existing.expires_at is not None:
        return False
    existing.expires_at = candidate.expires_at
    await session.flush()
    return True


async def import_credentials(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    salt: str,
    include_env: bool = False,
    dry_run: bool = False,
    max_credentials: int = DEFAULT_MAX_CREDENTIALS_PER_USER,
) -> ImportReport:
    """Register every discovered credential against *user_id*.

    Idempotent by fingerprint: a second run reports `already-present` rather
    than creating a duplicate, which is what makes "just run it again" always
    the right answer. A credential the scrubber refuses is reported as
    `refused` with the reason and the import continues -- one bad value must
    not cost the user the credentials that were fine.
    """
    report = ImportReport()
    for candidate in discover(include_env=include_env):
        base = {
            "source": candidate.source,
            "provider": candidate.provider.value,
            "kind": candidate.kind.value,
            "label": candidate.label,
        }
        if dry_run:
            report.outcomes.append(
                ImportOutcome(**base, status="skipped", detail="dry run")
            )
            continue
        try:
            credential = await register_credential(
                session,
                store,
                user_id=user_id,
                provider=candidate.provider,
                kind=candidate.kind,
                label=candidate.label,
                secret=candidate.secret,
                salt=salt,
                expires_at=candidate.expires_at,
                max_credentials=max_credentials,
            )
        except CredentialConflict as exc:
            detail = str(exc)
            if await _backfill_expiry(session, candidate, user_id=user_id, salt=salt):
                # Same bytes means the same token means the same expiry, so
                # this only ever *fills in* a date we previously could not read
                # -- which is precisely the case for every Codex credential
                # imported before `jwt_expiry` existed. It never overwrites a
                # known expiry with a different one.
                detail += "; expiry backfilled"
            report.outcomes.append(
                ImportOutcome(**base, status="already-present", detail=detail)
            )
        except CredentialTooShort as exc:
            report.outcomes.append(
                ImportOutcome(**base, status="refused", detail=exc.reason)
            )
        except CredentialLimitExceeded as exc:
            # The vault is full (424 cap): say so per row and keep sweeping.
            report.outcomes.append(
                ImportOutcome(**base, status="refused", detail=str(exc))
            )
        except CredentialShapeRejected as exc:
            # One wrong file must not abort the sweep: the other discovered
            # credentials are still good and the report says which one was not.
            report.outcomes.append(
                ImportOutcome(**base, status="refused", detail=str(exc))
            )
        else:
            report.outcomes.append(
                ImportOutcome(**base, status="imported", hint=credential.hint)
            )
    return report
