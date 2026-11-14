"""The fake `api.github.com` (`../../world/github-rest.md`): App tokens, one pull request read, the account."""

from __future__ import annotations

import copy
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import jwt
from exchange import Answer, Call, Log

#: GitHub refuses an App assertion that lasts over ten minutes.
ASSERTION_LIMIT = 600
TOKEN_SECONDS = 3600
MINT = re.compile(r"/app/installations/(\d+)/access_tokens")
PULL = re.compile(r"/repos/([^/]+/[^/]+)/pulls/(\d+)")
NOT_FOUND = {"message": "Not Found", "documentation_url": "https://docs.github.com/rest", "status": "404"}
BAD_CREDENTIALS = {"message": "Bad credentials", "documentation_url": "https://docs.github.com/rest", "status": "401"}
PULL_DOCS = "https://docs.github.com/rest/pulls/pulls#get-a-pull-request"


class GithubRest:
    """One App's installations, the tokens it minted, pull requests by repository, and accounts by sign-in."""

    #: The host this fake answers for, the contract's `Fake answers for:` line.
    HOSTS = ("api.github.com",)

    def __init__(
        self,
        log: Log,
        *,
        app_id: str,
        public_key: str,
        installations: Mapping[int, Sequence[str]],
        users: Mapping[str, Mapping[str, Any]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Hold the App's public key, each installation's repositories and each sign-in's account."""
        self._log = log
        self._app_id = app_id
        self._public_key = public_key
        self._installations = {number: list(repos) for number, repos in installations.items()}
        self._users = {token: dict(user) for token, user in users.items()}
        self._clock = clock
        self._tokens: dict[str, dict[str, Any]] = {}
        self._pulls: dict[tuple[str, int], dict[str, Any]] = {}
        self._lock = threading.Lock()

    def open_pull(self, repo: str, number: int, *, head: str, title: str) -> None:
        """Record an open pull request, as the world does when one is created."""
        with self._lock:
            self._pulls[(repo, number)] = {"state": "open", "merged": False, "head": head, "title": title}

    def close_pull(self, repo: str, number: int, *, merged: bool) -> None:
        """Close a pull request, merged or not, as the world does when its owner acts."""
        with self._lock:
            self._pulls[(repo, number)].update(state="closed", merged=merged)

    def answer(self, call: Call) -> Answer:
        """Answer one request, one at a time, and log it without any token it carried or returned."""
        with self._lock:
            entry, answer = self._route(call)
            self._log.add("github-rest", {"verb": call.method, "path": call.path, **entry, "status": answer.status})
            return Answer(answer.status, copy.deepcopy(answer.body))

    def _route(self, call: Call) -> tuple[dict[str, Any], Answer]:
        """Find the call's handler; a host or a path nothing serves is a logged 404."""
        if call.host not in self.HOSTS:
            return {"call": "unknown_host", "host": call.host}, Answer(404, NOT_FOUND)
        bearer = call.headers.get("authorization", "").removeprefix("Bearer ")
        mint, pull = MINT.fullmatch(call.path), PULL.fullmatch(call.path)
        if call.method == "POST" and mint:
            return self._mint(int(mint.group(1)), bearer, call.json())
        if call.method == "GET" and pull:
            return {"call": "pull"}, self._read_pull(pull.group(1), int(pull.group(2)), bearer)
        if call.method == "GET" and call.path == "/user":
            user = self._users.get(bearer)
            return {"call": "user"}, Answer(200, user) if user else Answer(401, BAD_CREDENTIALS)
        return {"call": "unknown_route"}, Answer(404, NOT_FOUND)

    def _signed_by_the_app(self, assertion: str) -> bool:
        """Whether GitHub would take the assertion: the App's key and id, in date, ten minutes at most."""
        try:
            claims = jwt.decode(assertion, self._public_key, algorithms=["RS256"], options={"require": ["exp", "iat"]})
        except jwt.PyJWTError:
            return False
        return claims.get("iss") == self._app_id and claims["exp"] - claims["iat"] <= ASSERTION_LIMIT

    def _mint(self, installation: int, assertion: str, body: Any) -> tuple[dict[str, Any], Answer]:
        """Issue a token for the asked repositories and permissions, when the installation holds them."""
        fields = body if isinstance(body, dict) else {}
        names, permissions = fields.get("repositories"), fields.get("permissions")
        entry = {"call": "mint", "repositories": names, "permissions": permissions}
        if not self._signed_by_the_app(assertion):
            return entry, Answer(401, {**BAD_CREDENTIALS, "message": "A JSON web token could not be decoded"})
        if installation not in self._installations:
            return entry, Answer(404, NOT_FOUND)
        held = {repo.split("/")[1]: repo for repo in self._installations[installation]}
        asked = names if isinstance(names, list) else []
        if (
            not asked
            or not isinstance(permissions, dict)
            or any(not isinstance(name, str) or name not in held for name in asked)
        ):
            return entry, Answer(422, {"message": "Validation Failed", "status": "422"})
        token = f"ghs_eval{len(self._tokens) + 1:028d}"
        granted = {"metadata": "read", **permissions}
        self._tokens[token] = {"repositories": [held[name] for name in asked], "permissions": granted}
        rows = [{"id": index, "name": name, "full_name": held[name]} for index, name in enumerate(asked, start=1)]
        expires = datetime.fromtimestamp(self._clock() + TOKEN_SECONDS, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return entry, Answer(
            201,
            {
                "token": token,
                "expires_at": expires,
                "permissions": granted,
                "repository_selection": "selected",
                "repositories": rows,
            },
        )

    def _read_pull(self, repo: str, number: int, bearer: str) -> Answer:
        """One pull request, to a token minted for its repository; GitHub hides the rest as a 404."""
        token = self._tokens.get(bearer)
        if token is None:
            return Answer(401, BAD_CREDENTIALS)
        found = self._pulls.get((repo, number))
        if found is None or repo not in token["repositories"] or "pull_requests" not in token["permissions"]:
            return Answer(404, {**NOT_FOUND, "documentation_url": PULL_DOCS})
        return Answer(
            200,
            {
                "number": number,
                "state": found["state"],
                "merged": found["merged"],
                "draft": False,
                "title": found["title"],
                "html_url": f"https://github.com/{repo}/pull/{number}",
                "head": {"ref": found["head"]},
            },
        )
