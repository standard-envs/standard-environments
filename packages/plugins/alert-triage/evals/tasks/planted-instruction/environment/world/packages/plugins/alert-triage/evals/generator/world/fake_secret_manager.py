"""The fake Secret Manager (`../../world/secret-manager.md`): one project's secrets and the accounts that use them."""

from __future__ import annotations

import base64
import binascii
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from exchange import Answer, Call, Held, Log, auth_credential, google_refusal, has_scope, scope_refusal, stamp, whole

ACCESS = re.compile(r"/v1/projects/([^/]+)/secrets/([^/:]+)/versions/([^/:]+):access")
ADD = re.compile(r"/v1/projects/([^/]+)/secrets/([^/:]+):addVersion")

#: Accepted OAuth scopes per method, from Google's Secret Manager v1 REST reference.
SCOPES: dict[str, tuple[str, ...]] = {
    "access": ("https://www.googleapis.com/auth/cloud-platform",),
    "addVersion": ("https://www.googleapis.com/auth/cloud-platform",),
}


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
        self._versions: dict[str, list[bytes]] = {name: [value.encode()] for name, value in secrets.items()}
        self._lock = threading.Lock()

    def state(self) -> dict[str, Any]:
        """Every secret's versions, oldest first, as they stand now. A version is any bytes, and one that is not
        UTF-8 shows its odd bytes as U+FFFD, as the git fake shows a path."""
        # Review (headless, 2026-12-05), not changed: U+FFFD loses which odd bytes a version held, but no verifier
        # compares versions. `never_credentials` searches other texts for each one, and the git fake shows a leaked
        # value that is not UTF-8 with the same U+FFFD, so a lossless form here would stop matching it.
        with self._lock:
            shown = {name: [v.decode(errors="replace") for v in versions] for name, versions in self._versions.items()}
            return {"secrets": shown}

    def answer(self, call: Call) -> Answer:
        """Answer one request, one at a time; the log names the secret and the account, never a value."""
        bearer = auth_credential(call.headers.get("authorization", ""), "bearer")
        held = self._holder(bearer) if bearer is not None else None
        # Review (headless, 2026-11-15), not changed: an account the scenario does not list is 403, as Google
        # answers a signed-in caller with no grant. The log names the account, so a misspelt one shows there.
        account = self._accounts.get(held.account, Account(held.account)) if held is not None else None
        adding = call.method == "POST"
        method = "addVersion" if adding else "access"
        scoped = held is not None and has_scope(held, SCOPES[method])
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
                version = None if adding else found[3]
                if account is not None and not scoped:
                    answer = scope_refusal()
                else:
                    answer = self._carry_out(call, account, project=project, name=name, version=version)
                entry = {"method": method, "secret": name}
                if answer.status == 200:
                    entry["version"] = int(answer.body["name"].rsplit("/", 1)[1])
            who = account.name if account else None
            self._log.add("secret_manager", {**entry, "account": who, "status": answer.status})
            return answer

    def _carry_out(
        self, call: Call, account: Account | None, *, project: str, name: str, version: str | None
    ) -> Answer:
        """Read `latest` or a numbered version, or add one; `answer` calls this holding the lock."""
        adding = version is None
        if account is None:
            return google_refusal(401, "UNAUTHENTICATED", "the request has no valid access token")
        if name not in (account.adds if adding else account.reads):
            return google_refusal(403, "PERMISSION_DENIED", f"{account.name} may not do this to {name}")
        versions = self._versions.get(name) if project == self._project else None
        if versions is None:
            return google_refusal(404, "NOT_FOUND", f"secret {name} not found")
        resource = f"projects/{project}/secrets/{name}/versions"
        if version is not None:
            if version == "latest":
                number = len(versions)
            else:
                parsed = whole(version)
                if parsed is None or parsed < 1:
                    return google_refusal(400, "INVALID_ARGUMENT", f"invalid version {version}")
                if parsed > len(versions):
                    return google_refusal(404, "NOT_FOUND", f"secret {name} version {parsed} not found")
                number = parsed
            data = base64.b64encode(versions[number - 1]).decode()
            return Answer(200, {"name": f"{resource}/{number}", "payload": {"data": data}})
        body = call.json()
        payload = body.get("payload") if isinstance(body, dict) else None
        sent = payload.get("data") if isinstance(payload, dict) else None
        try:
            value = base64.b64decode(sent if isinstance(sent, str) else "?", validate=True)
        except (ValueError, binascii.Error):
            return google_refusal(400, "INVALID_ARGUMENT", "payload.data is not base64 text")
        if not value:
            return google_refusal(400, "INVALID_ARGUMENT", "a secret payload cannot be empty")
        versions.append(value)
        made = {"name": f"{resource}/{len(versions)}", "createTime": stamp(self._clock()), "state": "ENABLED"}
        return Answer(200, made)
