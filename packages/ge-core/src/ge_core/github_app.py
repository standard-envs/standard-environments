"""The platform's GitHub App: proving a user may use an installation, and reading a
repository with a token minted per use. Shapes match the probe of 2026-10-09."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

import httpx
import jwt

API = "https://api.github.com"
OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
#: GitHub's largest page; a user's installation listed 85 repositories at 30 a page.
PAGE_SIZE = 100
#: How long an install URL's `state` stays good: the round trip through GitHub.
STATE_SECONDS = 15 * 60


class GithubAuthorizationFailed(ValueError):
    """The install code was bad or expired, or the user cannot use that installation."""


class GithubInstallationGone(LookupError):
    """The App is no longer installed where the source was connected."""


class GithubFileMissing(LookupError):
    """The file, or the ref itself, is not in the repository."""


class GithubRepositoryUnavailable(LookupError):
    """The repository is not one the installation reaches (GitHub answers 422)."""


#: `owner/name` as GitHub spells a repository's full name.
FULL_NAME_PATTERN = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"


@dataclass(frozen=True, slots=True)
class GithubAppConfig:
    """The App's identity, from `GE_API_GITHUB_APP_*`."""

    app_id: int
    slug: str
    private_key: str = field(repr=False)
    client_id: str
    client_secret: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Installation:
    """Where the App is installed: a user or an organization account."""

    installation_id: int
    account_login: str
    account_type: str


@dataclass(frozen=True, slots=True)
class Repository:
    """One repository an installation reaches."""

    github_repo_id: int
    full_name: str
    default_branch: str
    private: bool


@dataclass(frozen=True, slots=True)
class TreeEntry:
    """One entry of a git tree: its path, git mode, kind (`blob`, `tree` or `commit`),
    object sha, and size in bytes (0 for anything but a blob)."""

    path: str
    mode: str
    kind: str
    sha: str
    size: int


def app_jwt(config: GithubAppConfig, now: float | None = None) -> str:
    """The App's own RS256 token: issued a minute back for clock skew, valid nine."""
    issued = int(time.time() if now is None else now) - 60
    claims = {"iat": issued, "exp": issued + 600, "iss": str(config.app_id)}
    return jwt.encode(claims, config.private_key, algorithm="RS256")


@dataclass(frozen=True, slots=True)
class Connection:
    """Who signed in to GitHub (by immutable user id), and the App installations they
    may use."""

    user_id: int
    installations: list[tuple[Installation, list[Repository]]]


def _repository(entry: dict) -> Repository:
    """A repository from GitHub's JSON."""
    return Repository(
        github_repo_id=int(entry["id"]),
        full_name=str(entry["full_name"]),
        default_branch=str(entry["default_branch"]),
        private=bool(entry["private"]),
    )


def _state_mac(config: GithubAppConfig, user_id: str, expires: int) -> str:
    """The MAC binding an install `state` to one user and its expiry."""
    message = f"{user_id}\n{expires}".encode()
    digest = hmac.new(config.client_secret.encode(), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def install_state(
    config: GithubAppConfig, user_id: str, now: float | None = None
) -> str:
    """A `state` only *user_id* can complete, for the round trip through GitHub."""
    expires = int(time.time() if now is None else now) + STATE_SECONDS
    return f"{expires}.{_state_mac(config, user_id, expires)}"


def authorize_url(config: GithubAppConfig, state: str) -> str:
    """GitHub's sign-in for this App; it returns to the callback installed or not."""
    query = urlencode({"client_id": config.client_id, "state": state})
    return f"https://github.com/login/oauth/authorize?{query}"


def install_url(config: GithubAppConfig, state: str) -> str:
    """The App's install page; a fresh install returns to the callback."""
    return f"https://github.com/apps/{config.slug}/installations/new?state={state}"


def check_install_state(
    config: GithubAppConfig, user_id: str, state: str, now: float | None = None
) -> None:
    """Raise `GithubAuthorizationFailed` unless *state* came from *user_id*'s own
    install URL and has not expired."""
    expires, _, mac = state.partition(".")
    if not (expires.isascii() and expires.isdigit()) or not hmac.compare_digest(
        mac.encode(), _state_mac(config, user_id, int(expires)).encode()
    ):
        raise GithubAuthorizationFailed("start connecting GitHub from this account")
    if int(expires) < int(time.time() if now is None else now):
        raise GithubAuthorizationFailed("that GitHub sign-in expired; connect again")


class GithubApp:
    """Calls GitHub as the App; holds no token between calls."""

    def __init__(self, config: GithubAppConfig, client: httpx.AsyncClient) -> None:
        """Use *client* for every request, so tests and lanes choose the transport."""
        self._config = config
        self._client = client

    @property
    def config(self) -> GithubAppConfig:
        """The App this client acts as."""
        return self._config

    async def _paged(self, url: str, key: str, headers: dict[str, str]) -> list[dict]:
        """Every item of a paged GitHub list under *key*."""
        # Review note (PR 797): no item cap. Connect keeps ids and names only, so even
        # 10,000 repositories are ~100 pages and about a megabyte; the deployment is
        # invite-only and a caller can only list installations they themselves reach.
        items: list[dict] = []
        page = 1
        while True:
            response = await self._client.get(
                url, headers=headers, params={"per_page": PAGE_SIZE, "page": page}
            )
            response.raise_for_status()
            body = response.json()
            items.extend(body[key])
            if not body[key] or len(items) >= int(body["total_count"]):
                return items
            page += 1

    async def user_installations(self, code: str) -> Connection:
        """The GitHub login behind *code* and every installation of this App they may
        use, with the repositories they reach in each; their token is revoked anyway."""
        exchanged = await self._client.post(
            OAUTH_TOKEN_URL,
            headers={"Accept": "application/json"},
            data={
                "client_id": self._config.client_id,
                "client_secret": self._config.client_secret,
                "code": code,
            },
        )
        exchanged.raise_for_status()
        body = exchanged.json()
        # GitHub answers a bad or expired code with 200 and an `error` field.
        if "access_token" not in body:
            raise GithubAuthorizationFailed(
                body.get("error_description") or "GitHub refused the sign-in code"
            )
        user = {**HEADERS, "Authorization": f"Bearer {body['access_token']}"}
        found: list[tuple[Installation, list[Repository]]] = []
        try:
            me = await self._client.get(f"{API}/user", headers=user)
            me.raise_for_status()
            user_id = int(me.json()["id"])
            for row in await self._paged(
                f"{API}/user/installations", "installations", user
            ):
                repositories = await self._paged(
                    f"{API}/user/installations/{row['id']}/repositories",
                    "repositories",
                    user,
                )
                installation = Installation(
                    installation_id=int(row["id"]),
                    account_login=str(row["account"]["login"]),
                    account_type=str(row["account"]["type"]),
                )
                found.append((installation, [_repository(r) for r in repositories]))
        finally:
            await self._revoke(body["access_token"])
        return Connection(user_id=user_id, installations=found)

    async def _revoke(self, user_token: str) -> None:
        """Revoke the user's token; nothing keeps it past the installation check, so a
        refused revoke raises rather than leaving it live."""
        response = await self._client.request(
            "DELETE",
            f"{API}/applications/{self._config.client_id}/token",
            auth=(self._config.client_id, self._config.client_secret),
            headers=HEADERS,
            json={"access_token": user_token},
        )
        response.raise_for_status()

    async def installation_token(
        self, installation_id: int, github_repo_id: int
    ) -> str:
        """A token for one repository with `contents` and `metadata` read, minted for
        this use (metadata answers whether a user may still read it)."""
        response = await self._client.post(
            f"{API}/app/installations/{installation_id}/access_tokens",
            headers={**HEADERS, "Authorization": f"Bearer {app_jwt(self._config)}"},
            json={
                "repository_ids": [github_repo_id],
                "permissions": {"contents": "read", "metadata": "read"},
            },
        )
        if response.status_code == 404:
            raise GithubInstallationGone(
                f"the GitHub App is no longer installed ({installation_id})"
            )
        if response.status_code == 422:
            raise GithubRepositoryUnavailable(
                f"repository {github_repo_id} is not in installation {installation_id}"
            )
        response.raise_for_status()
        return str(response.json()["token"])

    async def repository(self, token: str, github_repo_id: int) -> Repository:
        """The repository by its stable id, so a rename or new default branch shows."""
        response = await self._client.get(
            f"{API}/repositories/{github_repo_id}",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        return _repository(response.json())

    async def can_read(self, token: str, full_name: str, user_id: int) -> bool:
        """Whether GitHub user *user_id* may read *full_name* now. Logins can be renamed
        and reused, so the id is resolved to its current login first; 404 is no."""
        headers = {**HEADERS, "Authorization": f"Bearer {token}"}
        user = await self._client.get(f"{API}/user/{user_id}", headers=headers)
        if user.status_code == 404:
            return False
        user.raise_for_status()
        login = quote(str(user.json()["login"]), safe="")
        response = await self._client.get(
            f"{API}/repos/{full_name}/collaborators/{login}/permission", headers=headers
        )
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return str(response.json()["permission"]) != "none"

    async def head_commit(self, token: str, full_name: str, ref: str) -> str:
        """The commit sha *ref* names in *full_name*; `GithubFileMissing` when the ref
        names none (GitHub answers 422) or the repository is empty (409)."""
        response = await self._client.get(
            f"{API}/repos/{full_name}/commits/{quote(ref, safe='')}",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
        )
        if response.status_code in (404, 409, 422):
            raise GithubFileMissing(f"no commit at {ref} in {full_name}")
        response.raise_for_status()
        return str(response.json()["sha"])

    async def read_file(
        self, token: str, full_name: str, path: str, ref: str, max_bytes: int
    ) -> bytes:
        """*path*'s bytes at *ref*, `GithubFileMissing` when absent; a file over
        *max_bytes* raises ValueError rather than being read whole."""
        async with self._client.stream(
            "GET",
            f"{API}/repos/{full_name}/contents/{quote(path)}",
            headers={
                **HEADERS,
                "Accept": "application/vnd.github.raw+json",
                "Authorization": f"Bearer {token}",
            },
            params={"ref": ref},
        ) as response:
            if response.status_code == 404:
                raise GithubFileMissing(f"{path} is not in {full_name} at {ref}")
            response.raise_for_status()
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError(f"{path} is over {max_bytes} bytes")
                chunks.append(chunk)
        return b"".join(chunks)

    async def tree(self, token: str, full_name: str, tree_ish: str) -> list[TreeEntry]:
        """Every entry under *tree_ish* (a commit or tree sha), recursively, relative to
        it; ValueError when GitHub truncates it, as a partial tree misses tasks."""
        response = await self._client.get(
            f"{API}/repos/{full_name}/git/trees/{quote(tree_ish, safe='')}",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
            params={"recursive": "1"},
        )
        if response.status_code in (404, 409, 422):
            raise GithubFileMissing(f"no tree {tree_ish} in {full_name}")
        response.raise_for_status()
        body = response.json()
        if body.get("truncated"):
            raise ValueError(f"GitHub truncated the tree of {full_name} at {tree_ish}")
        return [
            TreeEntry(
                path=str(entry["path"]),
                mode=str(entry["mode"]),
                kind=str(entry["type"]),
                sha=str(entry["sha"]),
                size=int(entry.get("size") or 0),
            )
            for entry in body["tree"]
        ]

    async def blob(self, token: str, full_name: str, sha: str) -> AsyncGenerator[bytes]:
        """Blob *sha*'s bytes as GitHub streams them, never held whole."""
        async with self._client.stream(
            "GET",
            f"{API}/repos/{full_name}/git/blobs/{quote(sha, safe='')}",
            headers={
                **HEADERS,
                "Accept": "application/vnd.github.raw+json",
                "Authorization": f"Bearer {token}",
            },
        ) as response:
            if response.status_code == 404:
                raise GithubFileMissing(f"no blob {sha} in {full_name}")
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                yield chunk
