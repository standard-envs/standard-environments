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

Three sources, each discovered rather than assumed, each left out when absent
and reported with the reason when its file is there but unreadable:

* **Codex** -- `~/.codex-platform/auth.json`, the platform's own login (ADR-0008),
  imported whole because Harbor's codex agent (codex.py:1301) and the apex tasks'
  `[verifier.env]` `CODEX_AUTH_JSON_B64` accept only the whole file; the laptop
  CLI's `~/.codex/auth.json` gives only an API key, which no refresh revokes.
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

# Review finding (github-actions) invalid: this module docstring predates Code rule 2's
# limit, and #2895 only kept its source list true and made it two lines shorter; cutting
# it to two lines would drop the module's design notes, a change for its own PR.
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.db.tables import UserCredential
from ge_api.services.credential_files import (
    CLAUDE_CREDENTIALS_FILE as CLAUDE_CREDENTIALS_FILE,
)
from ge_api.services.credential_files import CODEX_AUTH_FILE as CODEX_AUTH_FILE
from ge_api.services.credential_files import CODEX_KEY_FILE as CODEX_KEY_FILE
from ge_api.services.credentials import (
    CredentialConflict,
    register_credential,
    store_credential_display,
)
from ge_api.services.task_qa_expiry import mark_expiring_sessions
from ge_core.credentials.oauth_refresh import codex_auth_expiry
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
    "ImportOutcome",
    "ImportReport",
    "Unreadable",
    "discover",
    "import_credentials",
]

#: macOS keychain service name Claude Code writes its OAuth bundle under.
CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"
#: `security`'s exit status when the keychain has no such entry (errSecItemNotFound).
SECURITY_ITEM_NOT_FOUND = 44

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
class Unreadable:
    """A credentials file or keychain entry that cannot be read, decoded as UTF-8 or
    parsed as a JSON object; the import reports it with `reason` and goes on."""

    provider: CredentialProvider
    kind: CredentialKind
    label: str
    source: str
    reason: str


@dataclass(frozen=True, slots=True)
class ImportOutcome:
    """What happened to one discovered credential. Safe to print."""

    source: str
    provider: str
    kind: str
    label: str
    status: str  # imported | already-present | refused | skipped | unreadable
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

    @property
    def unreadable(self) -> int:
        """Credentials files and keychain entries that could not be read or parsed."""
        return sum(1 for o in self.outcomes if o.status == "unreadable")


def _keychain_blob() -> bytes | None:
    """Claude Code's OAuth bundle via `security`, so `ge-api` needs no keychain library;
    none without `security` or the entry, else a `ValueError` naming the failure."""
    if shutil.which("security") is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            ["security", "find-generic-password", "-s", CLAUDE_KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(str(exc) or type(exc).__name__) from exc
    if completed.returncode == SECURITY_ITEM_NOT_FOUND:
        return None
    if completed.returncode != 0:
        error = completed.stderr.decode(errors="replace").strip()
        raise ValueError(error or f"security exited {completed.returncode}")
    printed = completed.stdout.strip()
    # `security -w` prints a value holding a non-ASCII byte as hex digits instead.
    if re.fullmatch(rb"(?:[0-9a-fA-F]{2})+", printed):
        return bytes.fromhex(printed.decode("ascii"))
    return printed


def _parse(blob: str) -> dict[str, object]:
    """The JSON object a credentials blob holds; `ValueError` saying why it has none."""
    try:
        parsed = json.loads(blob)
    except (ValueError, RecursionError) as exc:
        raise ValueError("not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("not a JSON object")
    return parsed


def _load(path: Path) -> tuple[str, dict[str, object]] | None:
    """A credentials file's text and object, none when it does not exist; `ValueError`
    naming why when it is there but cannot be read, decoded as UTF-8 or parsed."""
    try:
        blob = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise ValueError("not UTF-8") from exc
    except OSError as exc:
        raise ValueError(exc.strerror or type(exc).__name__) from exc
    return blob, _parse(blob)


def _decode(blob: bytes) -> tuple[str, dict[str, object]]:
    """A keychain blob's text and object; `ValueError` naming why it has none."""
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("not UTF-8") from exc
    return text, _parse(text)


def _claude_unreadable(source: str, reason: str) -> Unreadable:
    """Claude Code's sign-in at *source*, reported as unreadable for *reason*."""
    return Unreadable(
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        source=source,
        reason=reason,
    )


def _claude_sign_in(
    loaded: tuple[str, dict[str, object]], source: str
) -> Discovered | None:
    """The Claude Code sign-in a parsed blob from *source* holds, or none; an expiry no
    `datetime` can hold is left unset, as `jwt_expiry` leaves one."""
    oauth = loaded[1].get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return None
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        return None

    expires_at = None
    raw_expiry = oauth.get("expiresAt")
    if isinstance(raw_expiry, int | float):
        # Milliseconds since epoch, which is what Claude Code writes.
        try:
            expires_at = datetime.fromtimestamp(raw_expiry / 1000, tz=UTC)
        except (OverflowError, OSError, ValueError):
            expires_at = None

    subscription = oauth.get("subscriptionType")
    label = "claude-code subscription"
    if isinstance(subscription, str) and subscription:
        label = f"claude-code ({subscription}) subscription"

    return Discovered(
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label=label,
        secret=token,
        source=source,
        expires_at=expires_at,
    )


def _discover_claude() -> list[Discovered | Unreadable]:
    """Claude Code's sign-in from its keychain entry, else from its credentials file; a
    source that cannot be read is reported unless the other yields the sign-in."""
    keychain_source = f"keychain:{CLAUDE_KEYCHAIN_SERVICE}"
    failed: list[Discovered | Unreadable] = []
    try:
        blob = _keychain_blob()
        found = (
            None if blob is None else _claude_sign_in(_decode(blob), keychain_source)
        )
    except ValueError as exc:
        found, failed = None, [_claude_unreadable(keychain_source, str(exc))]
    if found is not None:
        return [found]
    source = str(CLAUDE_CREDENTIALS_FILE)
    try:
        loaded = _load(CLAUDE_CREDENTIALS_FILE)
    except ValueError as exc:
        return [*failed, _claude_unreadable(source, str(exc))]
    found = _claude_sign_in(loaded, source) if loaded is not None else None
    return [found] if found is not None else failed


def _read_codex(
    path: Path, kind: CredentialKind, label: str, found: list[Discovered | Unreadable]
) -> tuple[str, dict[str, object]] | None:
    """A Codex auth.json's text and object, none when it is missing or unreadable; an
    unreadable one goes into *found*, so it is reported and never aborts the import."""
    try:
        return _load(path)
    except ValueError as exc:
        found.append(
            Unreadable(
                provider=CredentialProvider.OPENAI,
                kind=kind,
                label=label,
                source=str(path),
                reason=str(exc),
            )
        )
        return None


def _discover_codex() -> list[Discovered | Unreadable]:
    """The sign-in in `~/.codex-platform/auth.json`, and an API key from that file or
    else the laptop CLI's `~/.codex/auth.json`, read only when that key is needed."""
    discovered: list[Discovered | Unreadable] = []
    platform = _read_codex(
        CODEX_AUTH_FILE,
        CredentialKind.OAUTH_SUBSCRIPTION,
        "codex auth.json",
        discovered,
    )
    blob, parsed = platform or ("", {})
    mode = parsed.get("auth_mode")
    tokens = parsed.get("tokens")
    if isinstance(tokens, dict):
        # The file states no expiry, but its access token's JWT does; the refresh
        # path's reader takes it, so a settings page can warn before a run fails.
        expires_at = codex_auth_expiry(blob)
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
    key_label = "codex auth.json OPENAI_API_KEY"
    key_source, api_key = CODEX_AUTH_FILE, parsed.get("OPENAI_API_KEY")
    if not (isinstance(api_key, str) and api_key):
        laptop = _read_codex(
            CODEX_KEY_FILE, CredentialKind.API_KEY, key_label, discovered
        )
        key_source, api_key = (
            CODEX_KEY_FILE,
            (laptop or ("", {}))[1].get("OPENAI_API_KEY"),
        )
    if isinstance(api_key, str) and api_key:
        discovered.append(
            Discovered(
                provider=CredentialProvider.OPENAI,
                kind=CredentialKind.API_KEY,
                secret=api_key,
                label=key_label,
                source=str(key_source),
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


def discover(*, include_env: bool = False) -> list[Discovered | Unreadable]:
    """Everything importable on this machine, in a stable order, each secret clean,
    and each credentials file or keychain entry that could not be read or parsed."""
    found: list[Discovered | Unreadable] = [*_discover_claude(), *_discover_codex()]
    if include_env:
        found.extend(_discover_env())
    # A value saved with stray whitespace would not match its old fingerprint here.
    # Left on purpose: production holds no import-created row (checked 2026-11-08)
    # and Codex writes auth.json with no final newline.
    return [
        replace(item, secret=without_stray_whitespace(item.secret))
        if isinstance(item, Discovered)
        else item
        for item in found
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
    # Registration left the registry lock held. Lock the credential as well
    # because a rejected probe can revoke it without the registry lock.
    existing = await session.scalar(
        sa.select(UserCredential)
        .where(
            UserCredential.user_id == user_id,
            UserCredential.provider == candidate.provider,
            UserCredential.fingerprint == fingerprint(candidate.secret, salt=salt),
            UserCredential.revoked_at.is_(None),
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if existing is None or existing.expires_at is not None:
        return False
    existing.expires_at = candidate.expires_at
    store_credential_display(existing)
    await session.flush()
    # A live conversation on this sign-in waits with no deadline, so a wake has it read
    # this expiry; the CLI sets no waker, so there the reconcile's nudge brings it.
    if await mark_expiring_sessions(session, credential_id=existing.credential_id):
        wake_dispatcher_on_commit(session.sync_session)
    return True


async def import_credentials(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    salt: str,
    include_env: bool = False,
    dry_run: bool = False,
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
        if isinstance(candidate, Unreadable):
            report.outcomes.append(
                ImportOutcome(**base, status="unreadable", detail=candidate.reason)
            )
            continue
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
                default_name=candidate.label,
                secret=candidate.secret,
                salt=salt,
                expires_at=candidate.expires_at,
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
