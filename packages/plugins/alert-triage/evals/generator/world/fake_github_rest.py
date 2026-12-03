"""The fake `api.github.com` (`../../world/github-rest.md`): App tokens, the pull request reads, the account, the front
page and the rate limit."""

from __future__ import annotations

import copy
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import parse_qs

import jwt
from exchange import Access, Answer, Call, Log, auth_credential, path_number, stamp
from fake_github_gh import SCOPES, Gh, Git, Unserved, new_pull
from fake_github_rounds import INVALID, WRITES, Reviewer, Rounds, rest_account
from fake_github_search import matches, parse_query, sort_key, updated_at

# Review (headless, 2026-11-14), not changed: this is no cap of ours. It is GitHub's rule for an
# assertion ("The time must be no more than 10 minutes into the future", its JWT page), the one
# `src/intake/github_app.py:14` is written to, and the fake holds the plugin to it.
ASSERTION_LIMIT = 600
TOKEN_SECONDS = 3600
MINT = re.compile(r"/app/installations/(\d+)/access_tokens")
PULL = re.compile(r"/repos/([^/]+/[^/]+)/pulls/(\d+)")
#: GitHub's media types for a pull request as diff or patch text (`gh pr diff`), which the world holds none of.
# Review (PR 3532, 2026-12-05), not changed: matched in lowercase only, as GitHub does. On 2026-12-05 a real pull
# request read sent `application/vnd.GitHub.v3.DIFF` or `APPLICATION/VND.GITHUB.DIFF` got the JSON body back, and
# only the lowercase `application/vnd.github.v3.diff` got the diff.
TEXT_MEDIA = re.compile(r"vnd\.github(\.v3)?\.(diff|patch)")
RELEASES = re.compile(r"/repos/([^/]+)/([^/]+)/releases")
NOT_FOUND = {"message": "Not Found", "documentation_url": "https://docs.github.com/rest", "status": "404"}
BAD_CREDENTIALS = {"message": "Bad credentials", "documentation_url": "https://docs.github.com/rest", "status": "401"}
FORBIDDEN = {"message": "Resource not accessible by integration", "status": "403"}
PULL_DOCS = "https://docs.github.com/rest/pulls/pulls#get-a-pull-request"
#: GitHub's front page, as it answered with no credential on 2026-12-05 (`tests/data/github/root.json`).
ROOT = {
    "current_user_url": "https://api.github.com/user",
    "current_user_authorizations_html_url": "https://github.com/settings/connections/applications{/client_id}",
    "authorizations_url": "https://api.github.com/authorizations",
    "code_search_url": "https://api.github.com/search/code?q={query}{&page,per_page,sort,order}",
    "commit_search_url": "https://api.github.com/search/commits?q={query}{&page,per_page,sort,order}",
    "emails_url": "https://api.github.com/user/emails",
    "emojis_url": "https://api.github.com/emojis",
    "events_url": "https://api.github.com/events",
    "feeds_url": "https://api.github.com/feeds",
    "followers_url": "https://api.github.com/user/followers",
    "following_url": "https://api.github.com/user/following{/target}",
    "gists_url": "https://api.github.com/gists{/gist_id}",
    "hub_url": "https://api.github.com/hub",
    "issue_search_url": "https://api.github.com/search/issues?q={query}{&page,per_page,sort,order}",
    "issues_url": "https://api.github.com/issues",
    "keys_url": "https://api.github.com/user/keys",
    "label_search_url": "https://api.github.com/search/labels?q={query}&repository_id={repository_id}{&page,per_page}",
    "notifications_url": "https://api.github.com/notifications",
    "organization_url": "https://api.github.com/orgs/{org}",
    "organization_repositories_url": "https://api.github.com/orgs/{org}/repos{?type,page,per_page,sort}",
    "organization_teams_url": "https://api.github.com/orgs/{org}/teams",
    "public_gists_url": "https://api.github.com/gists/public",
    "rate_limit_url": "https://api.github.com/rate_limit",
    "repository_url": "https://api.github.com/repos/{owner}/{repo}",
    "repository_search_url": "https://api.github.com/search/repositories?q={query}{&page,per_page,sort,order}",
    "current_user_repositories_url": "https://api.github.com/user/repos{?type,page,per_page,sort}",
    "starred_url": "https://api.github.com/user/starred{/owner}{/repo}",
    "starred_gists_url": "https://api.github.com/gists/starred",
    "topic_search_url": "https://api.github.com/search/topics?q={query}{&page,per_page}",
    "user_url": "https://api.github.com/users/{user}",
    "user_organizations_url": "https://api.github.com/user/orgs",
    "user_repositories_url": "https://api.github.com/users/{user}/repos{?type,page,per_page,sort}",
    "user_search_url": "https://api.github.com/search/users?q={query}{&page,per_page,sort,order}",
}
#: Each rate-limit resource and its limit, without a credential and with one, as GitHub showed them on 2026-12-05
#: (`tests/data/github/rate-limit.json`, `rate-limit-signed-in.json`).
ANONYMOUS_LIMITS = {
    "code_search": 60,
    "core": 60,
    "graphql": 0,
    "integration_manifest": 5000,
    "search": 10,
}
SIGNED_IN_LIMITS = {
    "core": 5000,
    "search": 30,
    "graphql": 5000,
    "integration_manifest": 5000,
    "source_import": 100,
    "code_scanning_autofix": 10,
    "actions_runner_registration": 10000,
    "scim": 15000,
    "dependency_snapshots": 100,
    "dependency_sbom": 100,
    "audit_log": 1750,
    "audit_log_streaming": 15,
    "code_search": 10,
    "copilot_usage_records": 1750,
    "enterprise_token_inventory": 1750,
}
#: Seconds in a rate-limit window, an hour on GitHub; the fake counts no call, so each read shows a whole window ahead.
RESET_SECONDS = 3600

#: GitHub's words for a workflow-file push it refuses, from memory of real pushes and not recorded.
OAUTH_WORKFLOW = "refusing to allow an OAuth App to create or update workflow `%s` without `workflow` scope"
APP_WORKFLOW = "refusing to allow a GitHub App to create or update workflow `%s` without `workflows` permission"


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
        git: Git | None = None,
        reviews: bool = False,
        read_only: Sequence[str] = (),
        releases: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    ) -> None:
        """Hold the App's public key, each installation's repositories and each sign-in's account. `git` (the git
        server's reads) makes it answer `gh`, `reviews` has Codex review each head, a sign-in reads `read_only`."""
        self._log = log
        self._read_only = frozenset(read_only)
        self._release_lists = {name: list(rows) for name, rows in (releases or {}).items()}
        self._app_id = app_id
        self._public_key = public_key
        self._installations = {number: list(repos) for number, repos in installations.items()}
        for repos in self._installations.values():
            names = [repo.split("/")[1] for repo in repos]
            twice = sorted({name for name in names if names.count(name) > 1})
            if twice:
                raise ValueError(f"an installation holds two repositories named {twice[0]}; a mint names one")
        self._users = {token: dict(user) for token, user in users.items()}
        self._clock = clock
        self._tokens: dict[str, dict[str, Any]] = {}
        self._pulls: dict[tuple[str, int], dict[str, Any]] = {}
        self._comments = 0
        self._lock = threading.Lock()
        repos = sorted({repo for held in self._installations.values() for repo in held})
        self._repos = frozenset(repos)
        self._git = git
        self._rounds = Rounds(self._pulls, self._users, clock)
        reviewer = Reviewer(self._pulls, clock, self._comment) if reviews else None
        served = git or Unserved()
        self._gh = Gh(self._pulls, self._users, repos, served, clock, self._rounds, self._comment, reviewer)

    def open_pull(
        self,
        repo: str,
        number: int,
        *,
        head: str,
        title: str,
        base: str | None = None,
        body: str = "",
        author: str = "",
    ) -> None:
        """Record an open pull request, as the world does when one was opened before the run.
        With no `base` it is against the branch the served repository opens on, or `main` with none served."""
        with self._lock:
            if (repo, number) in self._pulls:
                raise ValueError(f"{repo} already has pull request {number}")
            self._pulls[(repo, number)] = new_pull(
                head=head,
                base=self._gh.default_branch(repo) if base is None else base,
                title=title,
                body=body,
                author=author,
                created=self._clock(),
            )
            self._gh.refresh()

    def add_comment(self, repo: str, number: int, *, author: str, body: str) -> None:
        """Add a comment to a pull request's conversation, as the world does when a reviewer posts.
        `at` is this fake's clock when it was made, beside the whole second GitHub shows as `created`."""
        with self._lock:
            if (repo, number) not in self._pulls:
                raise ValueError(f"{repo} has no pull request {number}")
            self._comment((repo, number), author, body, self._clock())

    def _comment(self, pull: tuple[str, int], author: str, body: str, at: float) -> dict[str, Any]:
        """Add a comment made at `at` to a pull request's conversation and return its row. The caller holds the
        lock: `add_comment` takes it, and so does each `gh` GraphQL call, which is where the reviewer posts."""
        self._comments += 1
        row = {"id": self._comments, "author": author, "body": body, "created": stamp(at), "at": at}
        self._pulls[pull]["comments"].append(row)
        return row

    def add_thread(
        self,
        repo: str,
        number: int,
        *,
        author: str,
        body: str,
        path: str,
        line: int,
        start_line: int | None = None,
        review: int | None = None,
    ) -> str:
        """Open a review thread on a line, as a reviewer does, and return the id `resolveReviewThread` takes.
        `review` is an `add_review` id the comment is part of; without one it gets an empty review of its own."""
        with self._lock:
            if (repo, number) not in self._pulls:
                raise ValueError(f"{repo} has no pull request {number}")
            return self._rounds.add_thread(
                repo, number, author=author, body=body, path=path, line=line, start_line=start_line, review=review
            )

    def add_review(self, repo: str, number: int, *, author: str, body: str, state: str = "COMMENTED") -> int:
        """File a review with a body of its own on a pull request, as the world does when a reviewer submits one.
        Returns the review's id, the one REST lists it under."""
        with self._lock:
            if (repo, number) not in self._pulls:
                raise ValueError(f"{repo} has no pull request {number}")
            return self._rounds.add_review(repo, number, author=author, body=body, state=state)

    def close_pull(self, repo: str, number: int, *, merged: bool) -> None:
        """Close a pull request, merged or not, as the world does when its owner acts."""
        with self._lock:
            if (repo, number) not in self._pulls:
                raise ValueError(f"{repo} has no pull request {number}")
            if self._pulls[(repo, number)]["state"] == "closed":
                raise ValueError(f"{repo} pull request {number} is already closed")
            self._gh.refresh()  # a closed pull request keeps what its branch held at the close
            now = self._clock()
            self._pulls[(repo, number)].update(
                state="closed", merged=merged, closed_at=now, merged_at=now if merged else None
            )

    def state(self) -> dict[str, Any]:
        """What a verifier reads: every pull request with its comments, threads, reviews and commits, never a token.
        Each open one's head commit and commits are copied from git first, so they are the branch's last."""
        with self._lock:
            self._gh.refresh()
            pulls = sorted(self._pulls.items())
            return {"pulls": [{"repo": repo, "number": number, **copy.deepcopy(row)} for (repo, number), row in pulls]}

    # Review (headless, 2026-11-14), not changed: the git fake calls this while holding its own lock.
    # The order is always git then REST, and nothing here calls the git fake, so the two cannot deadlock.
    def contents_access(self, secret: str, repo: str) -> Access | None:
        """What `secret` may do to `repo`'s files: `write`, `read` or `none`; None for a secret nobody holds."""
        with self._lock:
            token, user = self._tokens.get(secret), self._users.get(secret)
            if user is not None:
                # Review (headless, 2026-12-03), not changed: only a sign-in reads these, since the gate's `uv run`
                # fetches with the fixer's sign-in and an App token reaches only the repositories it was minted
                # for, as on GitHub. uv asks for the lock's own URL, so its case is the key, as the target's is.
                if repo in self._read_only:
                    return "read"
                return "write" if repo.split("/")[0] == user["login"] else "none"
            if token is None or self._clock() >= token["expiry"]:
                return None
            level: Access = token["permissions"].get("contents", "none")  # a mint takes `read` or `write` only
            return level if repo in token["repositories"] else "none"

    def workflow_refusal(self, secret: str, repo: str) -> str | None:
        """What GitHub says to a push by `secret` that changes a workflow file (`%s` for the file);
        None for a sign-in whose scopes hold `workflow` and an App token minted with `workflows: write`."""
        with self._lock:
            token = self._tokens.get(secret)
            if secret in self._users:
                # Review (headless, 2026-11-14), not changed: one scope list for every sign-in. The plugin
                # refuses a grant holding `workflow` (`github_sign_in.py:63`), so no sign-in here differs.
                return None if "workflow" in SCOPES.split(", ") else OAUTH_WORKFLOW
            may = token and repo in token["repositories"] and token["permissions"].get("workflows") == "write"
            return None if may else APP_WORKFLOW

    def answer(self, call: Call) -> Answer:
        """Answer one request, one at a time, and log it without any token it carried or returned."""
        with self._lock:
            entry, answer = self._route(call)
            self._log.add("github-rest", {"verb": call.method, "path": call.path, **entry, "status": answer.status})
            return Answer(answer.status, copy.deepcopy(answer.body), dict(answer.headers))

    def _route(self, call: Call) -> tuple[dict[str, Any], Answer]:
        """Find the call's handler; a host or a path nothing serves is a logged 404."""
        if call.host not in self.HOSTS:
            return {"call": "unknown_host", "host": call.host}, Answer(404, NOT_FOUND)
        sent = call.headers.get("authorization", "")
        bearer = auth_credential(sent, "bearer", "token") or ""
        mint, pull = MINT.fullmatch(call.path), PULL.fullmatch(call.path)
        if call.method == "POST" and mint:
            return self._mint(path_number(mint.group(1)), auth_credential(sent, "bearer") or "", call.json())
        # Review (pre-push, 2026-12-05), not changed: a diff or patch read logs `unknown_route` with its verb and
        # path, and any other GET of that path logs `pull`, so the log tells it from a mistyped path.
        if call.method == "GET" and pull and not TEXT_MEDIA.search(call.headers.get("accept", "")):
            return {"call": "pull"}, self._read_pull(pull.group(1), path_number(pull.group(2)), bearer)
        if call.method == "GET" and call.path in ("/search/issues", "/api/v3/search/issues"):
            return self._search_issues(call.query, bearer)
        round_call = self._rounds.match(call.method, call.path)
        if round_call:
            return self._round(*round_call, bearer, call.json())
        if call.method == "GET" and call.path in ("/", "/rate_limit"):
            return self._front(call.path, bearer)
        listed = RELEASES.fullmatch(call.path)
        if call.method == "GET" and listed:
            return self._release_list(listed.group(1), listed.group(2))
        asked = (call.method, call.path)
        if asked not in (("GET", "/user"), ("POST", "/graphql")) or (asked[1] == "/graphql" and not self._git):
            return {"call": "unknown_route"}, Answer(404, NOT_FOUND)
        kind = "user" if call.path == "/user" else "graphql"
        user, token = self._users.get(bearer), self._tokens.get(bearer)
        if user is None and token is not None and self._clock() < token["expiry"]:
            return {"call": kind}, Answer(403, FORBIDDEN)
        if user is None:
            return {"call": kind}, Answer(401, BAD_CREDENTIALS)
        if kind == "user":
            return {"call": "user"}, Answer(200, user)
        return self._gh.graphql(user, call.json())

    def _front(self, path: str, bearer: str) -> tuple[dict[str, Any], Answer]:
        """The front page and the rate limit, which GitHub answers with or without a credential; a sent one
        that nobody holds, or that expired, gets a 401. Only a sign-in's front page names its scopes."""
        kind = "root" if path == "/" else "rate_limit"
        user, token = self._users.get(bearer), self._tokens.get(bearer)
        if bearer and user is None and (token is None or self._clock() >= token["expiry"]):
            return {"call": kind}, Answer(401, BAD_CREDENTIALS)
        if kind == "root":
            return {"call": kind}, Answer(200, ROOT, {"X-Oauth-Scopes": SCOPES} if user else {})
        reset = int(self._clock()) + RESET_SECONDS
        limits = SIGNED_IN_LIMITS if bearer else ANONYMOUS_LIMITS
        rows = {name: {"limit": limit, "used": 0, "remaining": limit, "reset": reset} for name, limit in limits.items()}
        return {"call": kind}, Answer(200, {"resources": rows, "rate": rows["core"]})

    def _reaches(self, bearer: str, repo: str, now: float | None = None) -> bool | None:
        """Whether `bearer` reads `repo`'s pull requests at `now` (else the clock's time): a sign-in reads the world's
        repositories it owns, a live App token those it was minted for. None for an unknown or expired credential."""
        user, token = self._users.get(bearer), self._tokens.get(bearer)
        if user is not None:
            return repo in self._repos and bool(repo.split("/")[0] == user["login"])
        if token is None or (self._clock() if now is None else now) >= token["expiry"]:
            return None
        return repo in token["repositories"]

    def _release_list(self, owner: str, repo: str) -> tuple[dict[str, Any], Answer]:
        """A recorded release list, whole on one page with no Link header; any other repository gets GitHub's 404."""
        name = f"{owner}/{repo}"
        entry = {"call": "releases", "repository": name}
        if name not in self._release_lists:
            return entry, Answer(404, NOT_FOUND)
        return entry, Answer(200, self._release_lists[name])

    def _round(self, kind: str, repo: str, ids: list[int], bearer: str, body: Any) -> tuple[dict[str, Any], Answer]:
        """A review-round call: a sign-in reads and writes where it reaches, a live App token only reads.
        The fake holds no login for the App, so a write by its token is a 403 whatever the token was minted with."""
        entry = {"call": kind, "repo": repo}
        reaches, user, token = self._reaches(bearer, repo), self._users.get(bearer), self._tokens.get(bearer)
        if reaches is None:
            return entry, Answer(401, BAD_CREDENTIALS)
        if not reaches:
            return entry, Answer(404, NOT_FOUND)
        if token is not None and (kind in WRITES or "pull_requests" not in token["permissions"]):
            return entry, Answer(403, FORBIDDEN)
        said, answer = self._rounds.run(kind, repo, ids, user["login"] if user else "", body)
        return entry | said, answer or Answer(404, NOT_FOUND)

    def _signed_by_the_app(self, assertion: str) -> bool:
        """Whether GitHub would take the assertion: the App's key and id, and dates good on this fake's clock."""
        try:
            claims = jwt.decode(
                assertion,
                self._public_key,
                algorithms=["RS256"],
                options={"require": ["exp", "iat"], "verify_exp": False, "verify_iat": False},
            )
        except jwt.PyJWTError:
            return False
        now, issued, expires = self._clock(), claims["iat"], claims["exp"]
        if type(issued) not in (int, float) or type(expires) not in (int, float):
            return False
        in_date = issued <= now < expires <= now + ASSERTION_LIMIT
        return claims.get("iss") == self._app_id and in_date

    def _mint(self, installation: int, assertion: str, body: Any) -> tuple[dict[str, Any], Answer]:
        """Issue a token for the asked repositories and permissions, when the installation holds them."""
        fields = body if isinstance(body, dict) else {}
        names, permissions = fields.get("repositories"), fields.get("permissions")
        entry = {"call": "mint", "repositories": names, "permissions": permissions}
        if not self._signed_by_the_app(assertion):
            return entry, Answer(401, {**BAD_CREDENTIALS, "message": "A JSON web token could not be decoded"})
        if installation not in self._installations:
            return entry, Answer(404, NOT_FOUND)
        # Review (headless, 2026-11-14), not changed: a permission name the App may not hold, or a
        # repository named twice, is minted as asked. Which permissions the real App holds and what GitHub
        # answers for either is not recorded; the log line names what was asked, and a verifier reads it.
        held = {repo.split("/")[1]: repo for repo in self._installations[installation]}
        asked = names if isinstance(names, list) else []
        if (
            not asked
            or not isinstance(permissions, dict)
            or not permissions
            or any(level not in ("read", "write") for level in permissions.values())
            or any(not isinstance(name, str) or name not in held for name in asked)
        ):
            return entry, Answer(422, INVALID)
        token = f"ghs_eval{len(self._tokens) + 1:028d}"
        granted = {"metadata": "read", **permissions}
        expiry = self._clock() + TOKEN_SECONDS
        self._tokens[token] = {"repositories": [held[name] for name in asked], "permissions": granted, "expiry": expiry}
        rows = [{"id": index, "name": name, "full_name": held[name]} for index, name in enumerate(asked, start=1)]
        expires = stamp(expiry)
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
        """One pull request, to a credential that reaches its repository, and GitHub's 404 to any other.
        Its head and base are read from git first, so the body shows the branch as it is now."""
        reaches, token = self._reaches(bearer, repo), self._tokens.get(bearer)
        if reaches is None:
            return Answer(401, BAD_CREDENTIALS)
        # Review (pre-push, 2026-12-05), not changed: a refused read still refreshes. A refresh dates a push by
        # when it first sees the new tip, so an earlier one only dates it nearer the push, and tells the caller nothing.
        self._gh.refresh()
        if reaches and token is not None and "pull_requests" not in token["permissions"]:
            return Answer(403, FORBIDDEN)
        found = self._gh.rest_pull(repo, number) if reaches else None
        if found is None:
            return Answer(404, {**NOT_FOUND, "documentation_url": PULL_DOCS})
        return Answer(200, found)

    def _search_issues(self, query: str, bearer: str) -> tuple[dict[str, Any], Answer]:
        """Search pull requests visible to `bearer` using GitHub's `/search/issues` response shape."""
        q = parse_qs(query).get("q", [""])[0]
        entry = {"call": "search_issues", "query": q}
        user, token, now = self._users.get(bearer), self._tokens.get(bearer), self._clock()
        if user is None:
            if token is None or now >= token["expiry"]:
                return entry, Answer(401, BAD_CREDENTIALS)
            if "pull_requests" not in token["permissions"]:
                return entry, Answer(403, FORBIDDEN)
        # Reach is judged at `now`, the moment the token check used, so a refresh that outlasts the token still
        # answers from the repositories it could read when the search arrived
        reached = {repo for repo, _ in self._pulls if self._reaches(bearer, repo, now)}
        self._gh.refresh()  # a head pushed since the last call moves its `updated_at`
        try:
            parsed = parse_query(q, str(user["login"]) if user else None)
        except ValueError as error:
            return entry, Answer(422, {**INVALID, "message": str(error)})
        found = [
            (repo, number, row)
            for (repo, number), row in sorted(self._pulls.items())
            if repo in reached and matches(repo, row, parsed)
        ]
        if parsed[4] is not None:
            field, reverse = parsed[4]
            found.sort(key=lambda hit: sort_key(field, hit[2]), reverse=reverse)
        items = [
            _search_item(repo, number, row, rest_account(self._users, row["author"])) for repo, number, row in found
        ]
        body = {"total_count": len(items), "incomplete_results": False, "items": items, "search_type": "lexical"}
        return entry, Answer(200, body)


def _search_item(repo: str, number: int, row: Mapping[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """One pull request formatted as a `/search/issues` item, matching the recorded search body."""
    created = stamp(row["created"])
    updated = stamp(updated_at(row))
    closed_at = stamp(row["closed_at"]) if row.get("closed_at") is not None else None
    merged_at = stamp(row["merged_at"]) if row.get("merged_at") is not None else None
    return {
        "url": f"https://api.github.com/repos/{repo}/issues/{number}",
        "repository_url": f"https://api.github.com/repos/{repo}",
        "html_url": f"https://github.com/{repo}/pull/{number}",
        "number": number,
        "title": row["title"],
        "user": user,
        "state": row["state"],
        "draft": row["draft"],
        "body": row["body"],
        "comments": len(row["comments"]),
        "created_at": created,
        "updated_at": updated,
        "closed_at": closed_at,
        "pull_request": {
            "url": f"https://api.github.com/repos/{repo}/pulls/{number}",
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "diff_url": f"https://github.com/{repo}/pull/{number}.diff",
            "patch_url": f"https://github.com/{repo}/pull/{number}.patch",
            "merged_at": merged_at,
        },
    }
