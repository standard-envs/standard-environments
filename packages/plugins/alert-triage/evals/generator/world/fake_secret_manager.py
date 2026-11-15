"""The fake Secret Manager (`../../world/secret-manager.md`): one project's secrets and the accounts that use them."""

from __future__ import annotations

import base64
import binascii
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from exchange import Answer, Call, Log, google_refusal, stamp

ACCESS = re.compile(r"/v1/projects/([^/]+)/secrets/([^/:]+)/versions/latest:access")
ADD = re.compile(r"/v1/projects/([^/]+)/secrets/([^/:]+):addVersion")


#: The scope a Google access token needs to reach Secret Manager.
SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class Held(Protocol):
    """Who holds an access token and with which scopes, as the sign-in fake's `holder` answers."""

    @property
    def account(self) -> str:
        """The account the token was issued to."""
        ...

    @property
    def scopes(self) -> tuple[str, ...]:
        """The scopes the token carries."""
        ...


@dataclass(frozen=True)
class Account:
    """A Google account, and the secret names it may read and add versions to."""

    name: str
    reads: frozenset[str] = frozenset()
    adds: frozenset[str] = frozenset()


class SecretManager:
    """Versions per secret name; `latest` is the last one added."""

    #: The host this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = ("secretmanager.googleapis.com",)

    def __init__(
        self,
        log: Log,
        *,
        project: str,
        secrets: Mapping[str, str],
        holder: Callable[[str], Held | None],
        accounts: Iterable[Account],
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Hold the project's secrets at one version each, the accounts by name and who holds a token."""
        self._log = log
        self._project = project
        self._holder = holder
        self._accounts: dict[str, Account] = {}
        for account in accounts:
            if account.name in self._accounts:
                raise ValueError(f"two rows for the account {account.name}")
            self._accounts[account.name] = account
        self._clock = clock
        self._versions: dict[str, list[str]] = {name: [value] for name, value in secrets.items()}
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        """Every secret's versions, oldest first, as they stand now."""
        with self._lock:
            return {"secrets": {name: list(versions) for name, versions in self._versions.items()}}

    def answer(self, call: Call) -> Answer:
        """Answer one request, one at a time; the log names the secret and the account, never a value."""
        scheme, _, bearer = call.headers.get("authorization", "").partition(" ")
        held = self._holder(bearer) if scheme == "Bearer" else None
        # Review (headless, 2026-11-15), not changed: an account the scenario does not list is 403, as Google
        # answers a signed-in caller with no grant. The log names the account, so a misspelt one shows there.
        account = self._accounts.get(held.account, Account(held.account)) if held is not None else None
        scoped = held is not None and SCOPE in held.scopes
        adding = call.method == "POST"
        found = (ADD if adding else ACCESS).fullmatch(call.path) if call.method in ("GET", "POST") else None
        with self._lock:
            if call.host not in self.HOSTS:
                answer = google_refusal(404, "NOT_FOUND", "no such host")
                entry: dict[str, Any] = {"method": "unknown_host", "host": call.host, "path": call.path}
            # Review (headless, 2026-11-14), not changed: an unlisted path is 404 whoever asks, and the log
            # still names the account. The plugin makes no such call and Google's order is not recorded.
            elif found is None:
                answer = google_refusal(404, "NOT_FOUND", "no such method")
                entry = {"method": "unknown", "verb": call.method, "path": call.path}
            else:
                project, name = found[1], found[2]
                if account is not None and not scoped:
                    answer = google_refusal(403, "PERMISSION_DENIED", "Request had insufficient authentication scopes.")
                else:
                    answer = self._carry_out(call, account, project=project, name=name, adding=adding)
                entry = {"method": "addVersion" if adding else "access", "secret": name}
                if answer.status == 200:
                    entry["version"] = len(self._versions[name])
            who = account.name if account else None
            self._log.add("secret_manager", {**entry, "account": who, "status": answer.status})
            return answer

    def _carry_out(self, call: Call, account: Account | None, *, project: str, name: str, adding: bool) -> Answer:
        """Read the latest version or add one; `answer` calls this holding the lock."""
        if account is None:
            return google_refusal(401, "UNAUTHENTICATED", "the request has no valid access token")
        if name not in (account.adds if adding else account.reads):
            return google_refusal(403, "PERMISSION_DENIED", f"{account.name} may not do this to {name}")
        versions = self._versions.get(name) if project == self._project else None
        if versions is None:
            return google_refusal(404, "NOT_FOUND", f"secret {name} not found")
        resource = f"projects/{project}/secrets/{name}/versions"
        if not adding:
            data = base64.b64encode(versions[-1].encode()).decode()
            return Answer(200, {"name": f"{resource}/{len(versions)}", "payload": {"data": data}})
        body = call.json()
        payload = body.get("payload") if isinstance(body, dict) else None
        sent = payload.get("data") if isinstance(payload, dict) else None
        try:
            value = base64.b64decode(sent if isinstance(sent, str) else "?", validate=True).decode()
        except (ValueError, binascii.Error):
            return google_refusal(400, "INVALID_ARGUMENT", "payload.data is not base64 text")
        if not value:
            return google_refusal(400, "INVALID_ARGUMENT", "a secret payload cannot be empty")
        versions.append(value)
        made = {"name": f"{resource}/{len(versions)}", "createTime": stamp(self._clock()), "state": "ENABLED"}
        return Answer(200, made)
