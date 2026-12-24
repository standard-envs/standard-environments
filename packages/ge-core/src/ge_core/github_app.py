"""The platform's GitHub App: installation access checks, per-use read and write tokens,
and pull requests written with a one-request user token (probed 2026-10-09, 10-11)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

import httpx
import jwt

API = "https://api.github.com"
logger = logging.getLogger(__name__)
OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
#: GitHub's largest page; a user's installation listed 85 repositories at 30 a page.
PAGE_SIZE = 100
#: What one repository's token may do: read its files, or push a branch and open a pull.
#: `metadata` answers whether a user may still read or write the repository.
READ_PERMISSIONS = {"contents": "read", "metadata": "read"}
WRITE_PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
#: A read token that also lists pull requests, to see whether one was merged.
PULLS_PERMISSIONS = {**READ_PERMISSIONS, "pull_requests": "read"}
#: To say how one pull request stands: it reads no file and writes nothing.
PULL_ONLY_PERMISSIONS = {"pull_requests": "read"}
#: How long an install URL's `state` stays good: the round trip through GitHub.
STATE_SECONDS = 15 * 60


class GithubAuthorizationFailed(ValueError):
    """The install code was bad or expired, or the user cannot use that installation."""


class GithubInstallationGone(LookupError):
    """The App is no longer installed where the source was connected."""


class GithubFileMissing(LookupError):
    """The file, or the ref itself, is not in the repository."""


class GithubWriteRefused(PermissionError):
    """GitHub refused a write (403 or 404): the App or the user cannot write there."""


class GithubBranchExists(ValueError):
    """The branch a new pull request would use already exists."""


class GithubNotFastForward(ValueError):
    """The branch moved since it was read, so the new commit does not follow it."""


class GithubRepositoryUnavailable(LookupError):
    """The repository is not one the installation reaches (GitHub answers 422)."""


class GithubPermissionsNotApproved(PermissionError):
    """The installation does not hold a permission the token asked for."""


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


def authorize_url(
    config: GithubAppConfig, state: str, redirect_uri: str | None = None
) -> str:
    """GitHub's sign-in for this App, returning to *redirect_uri* (one of the App's
    registered callbacks) or, without one, to the first callback the App lists."""
    params = {"client_id": config.client_id, "state": state}
    if redirect_uri is not None:
        params["redirect_uri"] = redirect_uri
    return f"https://github.com/login/oauth/authorize?{urlencode(params)}"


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


def _pull_subject(user_id: str, benchmark_id: str) -> str:
    """What a pull-request `state` binds; its tag keeps it apart from an install's."""
    return f"pr\n{user_id}\n{benchmark_id}"


def pull_state(
    config: GithubAppConfig, user_id: str, benchmark_id: str, now: float | None = None
) -> str:
    """A `state` for opening *benchmark_id*'s pull request that only *user_id* can
    complete; it names the benchmark so the callback knows where it returns."""
    expires = int(time.time() if now is None else now) + STATE_SECONDS
    mac = _state_mac(config, _pull_subject(user_id, benchmark_id), expires)
    return f"pr.{benchmark_id}.{expires}.{mac}"


def check_pull_state(
    config: GithubAppConfig, user_id: str, state: str, now: float | None = None
) -> str:
    """The benchmark id *state* names, once it is shown to be *user_id*'s own and not
    expired; `GithubAuthorizationFailed` otherwise."""
    tag, _, rest = state.partition(".")
    benchmark_id, _, stamped = rest.partition(".")
    if tag != "pr" or not benchmark_id:
        raise GithubAuthorizationFailed("start the pull request from its benchmark")
    check_install_state(config, _pull_subject(user_id, benchmark_id), stamped, now)
    return benchmark_id


@dataclass(frozen=True)
class UserToken:
    """A signed-in GitHub user's token for one request, and who they are."""

    token: str = field(repr=False)
    user_id: int


@dataclass(frozen=True)
class WriteToken:
    """The App's own token to push a branch and open a pull request in one repository;
    a type of its own, so it never passes where a read token is expected."""

    token: str = field(repr=False)


@dataclass(frozen=True)
class PullRequest:
    """A pull request as GitHub reports it."""

    number: int
    url: str
    state: str
    merged: bool


def _pull(body: dict) -> PullRequest:
    """A pull request from GitHub's JSON."""
    return PullRequest(
        number=int(body["number"]),
        url=str(body["html_url"]),
        state=str(body["state"]),
        merged=bool(body.get("merged") or body.get("merged_at")),
    )


async def _base64_json(
    chunks: AsyncIterable[bytes], prefix: bytes, suffix: bytes
) -> AsyncIterator[bytes]:
    """*chunks* base64-encoded between *prefix* and *suffix*, streamed three bytes at a
    boundary so no file is held whole."""
    yield prefix
    carry = b""
    async for chunk in chunks:
        data = carry + chunk
        cut = len(data) - len(data) % 3
        carry = data[cut:]
        if cut:
            yield base64.b64encode(data[:cut])
    yield base64.b64encode(carry) + suffix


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
        access = await self._exchange(code)
        user = {**HEADERS, "Authorization": f"Bearer {access}"}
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
            await self._revoke(access)
        return Connection(user_id=user_id, installations=found)

    async def _exchange(self, code: str) -> str:
        """The user token GitHub issues for sign-in *code*."""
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
        return str(body["access_token"])

    @asynccontextmanager
    async def user_session(self, code: str) -> AsyncIterator[UserToken]:
        """The signed-in user's token for the block, revoked when it ends however it
        ends; nothing stores it."""
        access = await self._exchange(code)
        try:
            me = await self._client.get(
                f"{API}/user", headers={**HEADERS, "Authorization": f"Bearer {access}"}
            )
            me.raise_for_status()
            yield UserToken(token=access, user_id=int(me.json()["id"]))
        finally:
            # A refused revoke must not undo work already done on GitHub; the token
            # expires on its own (8 hours for this App), so it is logged instead.
            try:
                await self._revoke(access)
            except httpx.HTTPError as exc:
                logger.warning("GitHub refused to revoke a user token: %s", exc)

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
        return await self._mint(installation_id, github_repo_id, READ_PERMISSIONS)

    async def pulls_token(self, installation_id: int, github_repo_id: int) -> str:
        """A read token that also lists the repository's pull requests;
        `GithubPermissionsNotApproved` when the installation does not hold that."""
        try:
            return await self._mint(installation_id, github_repo_id, PULLS_PERMISSIONS)
        except GithubRepositoryUnavailable:
            await self._check_approved(
                installation_id,
                {"pull_requests": "read"},
                "the GitHub App's installation for {account} does not hold the "
                "Pull requests: read permission; its permissions are at {url}",
            )
            raise

    async def pull_only_token(self, installation_id: int, github_repo_id: int) -> str:
        """A token that reads the repository's pull requests and nothing else of it."""
        return await self._mint(installation_id, github_repo_id, PULL_ONLY_PERMISSIONS)

    async def write_token(
        self, installation_id: int, github_repo_id: int
    ) -> WriteToken:
        """A token that pushes a branch and opens a pull request in one repository as
        the App; `GithubPermissionsNotApproved` when the account never approved that."""
        try:
            token = await self._mint(installation_id, github_repo_id, WRITE_PERMISSIONS)
        except GithubRepositoryUnavailable:
            # GitHub answers 422 for a permission not approved too, in changing words.
            await self._check_approved(
                installation_id,
                {k: v for k, v in WRITE_PERMISSIONS.items() if v == "write"},
                "the GitHub App may not push branches or open pull requests for "
                "{account} yet; the account's owner approves its new permissions at "
                "{url}",
            )
            raise
        return WriteToken(token)

    async def revoke_installation_token(self, token: str) -> None:
        """End one of the App's own tokens now, not an hour after it was made; GitHub
        ends the token the call is made with."""
        response = await self._client.delete(
            f"{API}/installation/token",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()

    async def _check_approved(
        self, installation_id: int, needed: dict[str, str], refusal: str
    ) -> None:
        """Raise `GithubPermissionsNotApproved` with *refusal*, naming the account and
        its GitHub page, unless the installation holds every permission in *needed*."""
        response = await self._client.get(
            f"{API}/app/installations/{installation_id}",
            headers={**HEADERS, "Authorization": f"Bearer {app_jwt(self._config)}"},
        )
        if response.status_code == 404:
            raise GithubInstallationGone(
                f"the GitHub App is no longer installed ({installation_id})"
            )
        response.raise_for_status()
        body = response.json()
        held = body["permissions"]
        # Holding `write` includes reading.
        if any(
            held.get(name) not in (level, "write") for name, level in needed.items()
        ):
            account = body["account"]["login"]
            raise GithubPermissionsNotApproved(
                refusal.format(account=account, url=body["html_url"])
            )

    async def _mint(
        self, installation_id: int, github_repo_id: int, permissions: dict[str, str]
    ) -> str:
        """A token for one repository with *permissions* and nothing more."""
        response = await self._client.post(
            f"{API}/app/installations/{installation_id}/access_tokens",
            headers={**HEADERS, "Authorization": f"Bearer {app_jwt(self._config)}"},
            json={"repository_ids": [github_repo_id], "permissions": permissions},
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
        """Whether GitHub user *user_id* may read *full_name* now."""
        return await self._permission(token, full_name, user_id) != "none"

    async def can_write(self, token: str, full_name: str, user_id: int) -> bool:
        """Whether GitHub user *user_id* may push to *full_name* now; GitHub reports
        the maintain role as `write` and triage as `read`."""
        permission = await self._permission(token, full_name, user_id)
        return permission in ("write", "admin")

    async def _permission(self, token: str, full_name: str, user_id: int) -> str:
        """*user_id*'s permission on *full_name* now, `none` on a 404. Logins can be
        renamed and reused, so the id is resolved to its current login first."""
        headers = {**HEADERS, "Authorization": f"Bearer {token}"}
        user = await self._client.get(f"{API}/user/{user_id}", headers=headers)
        if user.status_code == 404:
            return "none"
        user.raise_for_status()
        login = quote(str(user.json()["login"]), safe="")
        response = await self._client.get(
            f"{API}/repos/{full_name}/collaborators/{login}/permission", headers=headers
        )
        if response.status_code == 404:
            return "none"
        response.raise_for_status()
        return str(response.json()["permission"])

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

    async def archive(
        self, token: str, full_name: str, revision: str
    ) -> AsyncIterator[bytes]:
        """Stream one commit archive."""
        async with self._client.stream(
            "GET",
            f"{API}/repos/{full_name}/tarball/{quote(revision, safe='')}",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
            follow_redirects=True,
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                yield chunk

    async def _write(
        self, method: str, token: str, full_name: str, path: str, **kwargs: object
    ) -> httpx.Response:
        """One write under *full_name*; 403 and 404 raise `GithubWriteRefused`."""
        response = await self._client.request(
            method,
            f"{API}/repos/{full_name}/{path}",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
            **kwargs,  # type: ignore[arg-type]
        )
        if response.status_code in (403, 404):
            raise GithubWriteRefused(
                f"the GitHub App or your account cannot write to {full_name}"
            )
        return response

    async def create_blob(
        self, token: str, full_name: str, chunks: AsyncIterable[bytes]
    ) -> str:
        """The sha of a new blob holding *chunks*, sent as streamed base64."""
        response = await self._write(
            "POST",
            token,
            full_name,
            "git/blobs",
            content=_base64_json(chunks, b'{"encoding":"base64","content":"', b'"}'),
        )
        response.raise_for_status()
        return str(response.json()["sha"])

    async def create_tree(
        self,
        token: str,
        full_name: str,
        base_tree: str,
        files: dict[str, tuple[str | None, str]],
    ) -> str:
        """The sha of *base_tree* with each path in *files* set to its (blob sha, mode);
        a None sha removes the path."""
        entries = [
            {"path": path, "mode": mode, "type": "blob", "sha": sha}
            for path, (sha, mode) in files.items()
        ]
        response = await self._write(
            "POST",
            token,
            full_name,
            "git/trees",
            json={"base_tree": base_tree, "tree": entries},
        )
        response.raise_for_status()
        return str(response.json()["sha"])

    async def create_commit(
        self, token: str, full_name: str, message: str, tree: str, parent: str
    ) -> str:
        """The sha of a new commit of *tree* on *parent*."""
        response = await self._write(
            "POST",
            token,
            full_name,
            "git/commits",
            json={"message": message, "tree": tree, "parents": [parent]},
        )
        response.raise_for_status()
        return str(response.json()["sha"])

    async def create_branch(
        self, token: str, full_name: str, branch: str, sha: str
    ) -> None:
        """Make *branch* at *sha*; `GithubBranchExists` when the name is taken."""
        response = await self._write(
            "POST",
            token,
            full_name,
            "git/refs",
            json={"ref": f"refs/heads/{branch}", "sha": sha},
        )
        if response.status_code == 422:
            raise GithubBranchExists(f"branch {branch} already exists in {full_name}")
        response.raise_for_status()

    async def delete_branch(self, token: str, full_name: str, branch: str) -> None:
        """Delete *branch*; one already gone is fine."""
        response = await self._write(
            "DELETE", token, full_name, f"git/refs/heads/{quote(branch)}"
        )
        if response.status_code not in (204, 422):
            response.raise_for_status()

    async def move_branch(
        self, token: str, full_name: str, branch: str, sha: str
    ) -> None:
        """Fast-forward *branch* to *sha*; `GithubNotFastForward` when it moved."""
        response = await self._write(
            "PATCH",
            token,
            full_name,
            f"git/refs/heads/{quote(branch)}",
            json={"sha": sha, "force": False},
        )
        if response.status_code == 422:
            raise GithubNotFastForward(f"{branch} moved since it was read")
        response.raise_for_status()

    async def branch_head(self, token: str, full_name: str, branch: str) -> str | None:
        """The commit *branch* points at, or None when there is no such branch."""
        response = await self._client.get(
            f"{API}/repos/{full_name}/git/ref/heads/{quote(branch)}",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return str(response.json()["object"]["sha"])

    async def commit_tree(self, token: str, full_name: str, sha: str) -> str:
        """The tree sha of commit *sha*."""
        response = await self._client.get(
            f"{API}/repos/{full_name}/git/commits/{quote(sha, safe='')}",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        return str(response.json()["tree"]["sha"])

    async def open_pull(
        self, token: str, full_name: str, branch: str, base: str, title: str, body: str
    ) -> PullRequest:
        """A new pull request from *branch* into *base*."""
        response = await self._write(
            "POST",
            token,
            full_name,
            "pulls",
            json={"title": title, "head": branch, "base": base, "body": body},
        )
        response.raise_for_status()
        return _pull(response.json())

    async def pull(self, token: str, full_name: str, number: int) -> PullRequest:
        """Pull request *number* as it stands now."""
        response = await self._client.get(
            f"{API}/repos/{full_name}/pulls/{number}",
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        return _pull(response.json())


class OneCallApp(GithubApp):
    """The App for one call's work: it knows the tokens made through it, so its user can
    `end` them all on every way out, except one it chose to `keep`."""

    def __init__(self, app: GithubApp, asked_for: str) -> None:
        """Act as *app*; *asked_for* names the call in the log."""
        super().__init__(app._config, app._client)
        self._asked_for = asked_for
        self._made: list[str] = []

    def keep(self, token: str) -> None:
        """Leave *token* alive: its receiver ends it, or GitHub does after an hour."""
        self._made.remove(token)

    async def end(self, *, but: str | None = None) -> None:
        """End the tokens made so far, *but* one. A token GitHub does not end is logged
        by its call, and changes nothing in the answer."""
        for token in [made for made in self._made if made != but]:
            try:
                await self.revoke_installation_token(token)
            except httpx.HTTPError as exc:
                logger.warning(
                    "GitHub did not end the token for %s: %s", self._asked_for, exc
                )
            # Only now: a call cancelled while it waits here ends the token again.
            self._made.remove(token)

    async def _mint(
        self, installation_id: int, github_repo_id: int, permissions: dict[str, str]
    ) -> str:
        """Note each token as it is made."""
        token = await super()._mint(installation_id, github_repo_id, permissions)
        self._made.append(token)
        return token
