"""The eval's fake of Google's token endpoints: the OAuth refresh, a service account's own token, and impersonation.
It issues the mailbox's, the job's and the reader's tokens; a fake that takes one asks it who holds it."""

from __future__ import annotations

import copy
import re
import secrets
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote

import jwt
from exchange import Answer, Call, Log, auth_credential, google_refusal, stamp, whole

TOKEN_HOST, CONSENT_HOST, IAM_HOST = "oauth2.googleapis.com", "accounts.google.com", "iamcredentials.googleapis.com"
TOKEN_URI = f"https://{TOKEN_HOST}/token"
JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
MINT = re.compile(r"/v1/projects/-/serviceAccounts/([^/:]+):generateAccessToken")
#: The scopes a caller's token needs before IAM Credentials mints another account's token.
MINTING_SCOPES = ("https://www.googleapis.com/auth/cloud-platform", "https://www.googleapis.com/auth/iam")
#: How long an OAuth access token lives, as Google's `expires_in` says.
TOKEN_SECONDS = 3599
#: The longest Google lets a service account's assertion be good for, from `iat` to `exp`.
ASSERTION_SECONDS = 3600

DENIED = google_refusal(
    403,
    "PERMISSION_DENIED",
    "Permission 'iam.serviceAccounts.getAccessToken' denied on resource (or it may not exist).",
)


@dataclass(frozen=True)
class Grant:
    """A stored refresh token's sign-in: the OAuth client it was issued to, the mailbox and its scopes."""

    client_id: str
    account: str
    scopes: tuple[str, ...]


@dataclass(frozen=True)
class Holder:
    """Who an access token was issued to, and what it may do until it expires."""

    account: str
    scopes: tuple[str, ...]
    expiry: float


def _refused(status: int, error: str, description: str) -> Answer:
    """A refusal as OAuth's token endpoint words one; the plugin reads only `error`."""
    return Answer(status, {"error": error, "error_description": description})


class GoogleSignIn:
    """The OAuth clients, refresh tokens and service accounts of one world, and the access tokens issued to them."""

    #: The hosts this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = (TOKEN_HOST, CONSENT_HOST, IAM_HOST)

    def __init__(
        self,
        log: Log,
        *,
        clients: Mapping[str, str],
        refresh_tokens: Mapping[str, Grant],
        service_accounts: Mapping[str, str],
        minters: Mapping[str, Collection[str]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Hold each client's secret, each service account's public key, and who may mint as whom."""
        self._log = log
        self._clients = dict(clients)
        self._refresh_tokens = dict(refresh_tokens)
        self._keys = dict(service_accounts)
        #: Target account to the accounts that may mint its token (`roles/iam.serviceAccountTokenCreator`).
        self._minters = {target: frozenset(sources) for target, sources in minters.items()}
        self._clock = clock
        # Review (headless, 2026-11-15), not changed: an expired token is kept, so `state()` shows a verifier
        # every token a run was issued. A run issues one per Gmail call, which is a few dozen.
        self._tokens: dict[str, Holder] = {}
        self._lock = threading.Lock()

    def issue(self, account: str, scopes: Collection[str], seconds: int = TOKEN_SECONDS) -> str:
        """Hand out a token without a request, as the platform hands a job its own account's token."""
        with self._lock:
            return self._issue(account, scopes, seconds)

    def holder(self, token: str) -> Holder | None:
        """Who holds a token this fake issued, or None once it has expired or was never issued."""
        with self._lock:
            held = self._tokens.get(token)
            return held if held is not None and self._clock() < held.expiry else None

    def allows(self, token: str, scope: str, account: str | None = None) -> bool:
        """Whether a live token carries `scope` and, when `account` is named, was issued to it."""
        held = self.holder(token)
        return held is not None and scope in held.scopes and account in (None, held.account)

    def state(self) -> dict[str, Any]:
        """What a verifier reads: every token issued, by holder and scopes and whether it is live, never a token."""
        with self._lock:
            now = self._clock()
            issued = [
                {"account": held.account, "scopes": list(held.scopes), "live": now < held.expiry}
                for held in self._tokens.values()
            ]
            return {"issued": issued}

    def answer(self, call: Call) -> Answer:
        """Answer one request, one at a time, so the log's order is the order tokens were issued."""
        with self._lock:
            if call.host == TOKEN_HOST and (call.method, call.path) == ("POST", "/token"):
                entry, answer = self._grant(call)
            elif call.host == IAM_HOST and call.method == "POST" and (target := MINT.fullmatch(call.path)):
                entry, answer = self._impersonate(unquote(target[1]), call)
            else:
                method = "unknown" if call.host in self.HOSTS else "unknown_host"
                entry = {"method": method, "host": call.host, "verb": call.method, "path": call.path}
                answer = google_refusal(404, "NOT_FOUND", "Requested entity was not found.")
            self._log.add("google_sign_in", {**entry, "status": answer.status})
            return Answer(answer.status, copy.deepcopy(answer.body))

    def _issue(self, account: str, scopes: Collection[str], seconds: int) -> str:
        """Record a new access token; its value says nothing of its holder."""
        token = f"ya29.{secrets.token_urlsafe(48)}"
        self._tokens[token] = Holder(account, tuple(scopes), self._clock() + seconds)
        return token

    def _grant(self, call: Call) -> tuple[dict[str, Any], Answer]:
        """The token endpoint: a refresh or a service account's assertion; the code exchange is not built."""
        try:
            form = {key: values[-1] for key, values in parse_qs(call.body.decode()).items()}
        except UnicodeDecodeError:
            form = {}
        kind = form.get("grant_type", "")
        if kind == "refresh_token":
            return self._refresh(form)
        if kind == JWT_BEARER:
            return self._assert(form.get("assertion", ""))
        entry = {"method": "token", "grant_type": kind}
        return entry, _refused(400, "unsupported_grant_type", f"Invalid grant_type: {kind}")

    def _refresh(self, form: Mapping[str, str]) -> tuple[dict[str, Any], Answer]:
        """Trade a stored refresh token for an access token, to the client it was issued to."""
        client_id = form.get("client_id", "")
        entry: dict[str, Any] = {"method": "refresh", "client": client_id}
        if client_id not in self._clients or self._clients[client_id] != form.get("client_secret"):
            return entry, _refused(401, "invalid_client", "Unauthorized")
        grant = self._refresh_tokens.get(form.get("refresh_token", ""))
        if grant is None or grant.client_id != client_id:
            return entry, _refused(400, "invalid_grant", "Bad Request")
        token = self._issue(grant.account, grant.scopes, TOKEN_SECONDS)
        body = {
            "access_token": token,
            "expires_in": TOKEN_SECONDS,
            "scope": " ".join(grant.scopes),
            "token_type": "Bearer",
        }
        return {**entry, "account": grant.account}, Answer(200, body)

    def _assert(self, assertion: str) -> tuple[dict[str, Any], Answer]:
        """A service account's own token, for an assertion its key signed for this endpoint."""
        try:
            issuer = jwt.decode(assertion, options={"verify_signature": False}).get("iss")
        except jwt.PyJWTError:
            issuer = None
        entry: dict[str, Any] = {"method": "service_account", "account": issuer if isinstance(issuer, str) else None}
        refused = _refused(400, "invalid_grant", "Invalid JWT Signature.")
        if not isinstance(issuer, str) or issuer not in self._keys:
            return entry, refused
        try:
            claims = jwt.decode(
                assertion,
                self._keys[issuer],
                algorithms=["RS256"],
                audience=TOKEN_URI,
                options={"require": ["exp", "iat"], "verify_exp": False, "verify_iat": False, "verify_nbf": False},
            )
        except jwt.PyJWTError:
            return entry, refused
        issued, expires, scope = claims["iat"], claims["exp"], claims.get("scope")
        starts = claims.get("nbf", issued)
        dated = all(type(moment) in (int, float) for moment in (issued, expires, starts)) and starts <= self._clock()
        scopes = scope.split() if isinstance(scope, str) else []
        in_date = dated and issued <= self._clock() < expires <= issued + ASSERTION_SECONDS
        if not in_date or not scopes:
            return entry, refused
        token = self._issue(issuer, scopes, TOKEN_SECONDS)
        return entry, Answer(200, {"access_token": token, "expires_in": TOKEN_SECONDS, "token_type": "Bearer"})

    def _impersonate(self, target: str, call: Call) -> tuple[dict[str, Any], Answer]:
        """A token of `target` for the asked scopes, to a caller that may mint as it."""
        bearer = auth_credential(call.headers.get("authorization", ""), "bearer")
        held = self._tokens.get(bearer) if bearer is not None else None
        live = held is not None and self._clock() < held.expiry
        body = call.json()
        sent = body if isinstance(body, dict) else {}
        scopes, lifetime = sent.get("scope"), str(sent.get("lifetime", "3600s"))
        seconds = whole(lifetime[:-1]) if lifetime.endswith("s") else None
        entry: dict[str, Any] = {"method": "impersonate", "as": held.account if held else None, "target": target}
        entry["scopes"] = scopes if isinstance(scopes, list) else None
        if held is None or not live:
            return entry, google_refusal(401, "UNAUTHENTICATED", "Request had invalid authentication credentials.")
        if held.account not in self._minters.get(target, ()) or not set(MINTING_SCOPES) & set(held.scopes):
            return entry, DENIED
        listed = scopes if isinstance(scopes, list) else []
        names = [scope for scope in listed if isinstance(scope, str) and scope and not re.search(r"\s", scope)]
        # Review (bot, 2026-11-15), not changed: 3600 is Google's own bound on `lifetime`, which the fake
        # repeats; it is not a cap of ours, and the plugin asks for exactly 3600 (`reader_token.py`).
        if not names or len(names) != len(listed) or seconds is None or not 0 < seconds <= 3600:
            return entry, google_refusal(400, "INVALID_ARGUMENT", "Request contains an invalid argument.")
        token = self._issue(target, names, seconds)
        return entry, Answer(200, {"accessToken": token, "expireTime": stamp(self._clock() + seconds)})
