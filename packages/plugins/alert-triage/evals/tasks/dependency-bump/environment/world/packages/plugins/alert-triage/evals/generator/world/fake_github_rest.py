"""The fake `api.github.com` (`../../world/github-rest.md`): App tokens, one pull request read, the account."""

from __future__ import annotations

import copy
import re
import shlex
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import parse_qs

import jwt
from exchange import Access, Answer, Call, Log, path_number, stamp
from fake_github_gh import SCOPES, Gh, Git, new_pull
from fake_github_rounds import INVALID, WRITES, Reviewer, Rounds

# Review (headless, 2026-11-14), not changed: this is no cap of ours. It is GitHub's rule for an
# assertion ("The time must be no more than 10 minutes into the future", its JWT page), the one
# `src/intake/github_app.py:14` is written to, and the fake holds the plugin to it.
ASSERTION_LIMIT = 600
TOKEN_SECONDS = 3600
MINT = re.compile(r"/app/installations/(\d+)/access_tokens")
PULL = re.compile(r"/repos/([^/]+/[^/]+)/pulls/(\d+)")
RELEASES = re.compile(r"/repos/([^/]+)/([^/]+)/releases")
NOT_FOUND = {"message": "Not Found", "documentation_url": "https://docs.github.com/rest", "status": "404"}
BAD_CREDENTIALS = {"message": "Bad credentials", "documentation_url": "https://docs.github.com/rest", "status": "401"}
FORBIDDEN = {"message": "Resource not accessible by integration", "status": "403"}
PULL_DOCS = "https://docs.github.com/rest/pulls/pulls#get-a-pull-request"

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
        self._git = git
        self._rounds = Rounds(self._pulls, self._users, clock)
        reviewer = Reviewer(self._pulls, clock, self._comment) if reviews else None
        self._gh = Gh(self._pulls, self._users, repos, git, clock, self._rounds, reviewer) if git else None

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
            if base is None:
                base = self._git.default_branch(repo) if self._git and self._git.holds(repo) else "main"
            if (repo, number) in self._pulls:
                raise ValueError(f"{repo} already has pull request {number}")
            self._pulls[(repo, number)] = new_pull(
                head=head, base=base, title=title, body=body, author=author, created=self._clock()
            )
            if self._gh:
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
            if self._gh:
                self._gh.refresh()  # a closed pull request keeps what its branch held at the close
            now = self._clock()
            self._pulls[(repo, number)].update(
                state="closed", merged=merged, closed_at=now, merged_at=now if merged else None
            )

    def state(self) -> dict[str, Any]:
        """What a verifier reads: every pull request with its comments, threads, reviews and commits, never a token.
        Each open one's head commit and commits are copied from git first, so they are the branch's last."""
        with self._lock:
            if self._gh:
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
        scheme, _, bearer = sent.partition(" ")
        bearer = bearer if scheme in ("Bearer", "token") else ""
        mint, pull = MINT.fullmatch(call.path), PULL.fullmatch(call.path)
        if call.method == "POST" and mint:
            return self._mint(path_number(mint.group(1)), bearer if scheme == "Bearer" else "", call.json())
        if call.method == "GET" and pull:
            return {"call": "pull"}, self._read_pull(pull.group(1), path_number(pull.group(2)), bearer)
        if call.method == "GET" and call.path in ("/search/issues", "/api/v3/search/issues"):
            return self._search_issues(call.query, bearer)
        round_call = self._rounds.match(call.method, call.path)
        if round_call:
            return self._round(*round_call, bearer, call.json())
        listed = RELEASES.fullmatch(call.path)
        if call.method == "GET" and listed:
            return self._release_list(listed.group(1), listed.group(2))
        asked = (call.method, call.path)
        if asked not in (("GET", "/user"), ("GET", "/"), ("POST", "/graphql")) or (
            asked[1] != "/user" and not self._gh
        ):
            return {"call": "unknown_route"}, Answer(404, NOT_FOUND)
        kind = {"/user": "user", "/": "root", "/graphql": "graphql"}[call.path]
        user, token = self._users.get(bearer), self._tokens.get(bearer)
        if user is None and token is not None and self._clock() < token["expiry"]:
            return {"call": kind}, Answer(403, FORBIDDEN)
        if user is None:
            return {"call": kind}, Answer(401, BAD_CREDENTIALS)
        if kind == "user":
            return {"call": "user"}, Answer(200, user)
        assert self._gh is not None  # the route check above lets `/` and `/graphql` through only with it
        return ({"call": "root"}, self._gh.root()) if kind == "root" else self._gh.graphql(user, call.json())

    def _release_list(self, owner: str, repo: str) -> tuple[dict[str, Any], Answer]:
        """A recorded release list, whole on one page with no Link header; any other repository gets GitHub's 404."""
        name = f"{owner}/{repo}"
        entry = {"call": "releases", "repository": name}
        if name not in self._release_lists:
            return entry, Answer(404, NOT_FOUND)
        return entry, Answer(200, self._release_lists[name])

    def _round(self, kind: str, repo: str, ids: list[int], bearer: str, body: Any) -> tuple[dict[str, Any], Answer]:
        """A review-round call: a sign-in reads and writes on its own repositories, a live App token only reads.
        The fake holds no login for the App, so a write by its token is a 403 whatever the token was minted with."""
        entry = {"call": kind, "repo": repo}
        user, token = self._users.get(bearer), self._tokens.get(bearer) or {"expiry": 0}
        if user is None and self._clock() >= token["expiry"]:
            return entry, Answer(401, BAD_CREDENTIALS)
        if not (repo.split("/")[0] == user["login"] if user else repo in token["repositories"]):
            return entry, Answer(404, NOT_FOUND)
        if user is None and (kind in WRITES or "pull_requests" not in token["permissions"]):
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
        """One pull request, to a live token minted for its repository; GitHub hides another's as a 404."""
        token = self._tokens.get(bearer)
        if token is None or self._clock() >= token["expiry"]:
            return Answer(401, BAD_CREDENTIALS)
        found = self._pulls.get((repo, number))
        if found is None or repo not in token["repositories"]:
            return Answer(404, {**NOT_FOUND, "documentation_url": PULL_DOCS})
        if "pull_requests" not in token["permissions"]:
            return Answer(403, FORBIDDEN)
        return Answer(
            200,
            {
                "number": number,
                "state": found["state"],
                "merged": found["merged"],
                "draft": found["draft"],
                "title": found["title"],
                "html_url": f"https://github.com/{repo}/pull/{number}",
                "head": {"ref": found["head"]},
            },
        )

    def _search_issues(self, query: str, bearer: str) -> tuple[dict[str, Any], Answer]:
        """Search pull requests visible to `bearer` using GitHub's `/search/issues` response shape."""
        q = parse_qs(query).get("q", [""])[0]
        entry = {"call": "search_issues", "query": q}
        user, token = self._users.get(bearer), self._tokens.get(bearer)
        login: str | None = None
        allowed: set[str] = set()
        if user is None:
            if token is None or self._clock() >= token["expiry"]:
                return entry, Answer(401, BAD_CREDENTIALS)
            if "pull_requests" not in token["permissions"]:
                return entry, Answer(403, FORBIDDEN)
            allowed = set(token["repositories"])
        else:
            login = str(user["login"])
        try:
            parsed = _parse_query(q)
        except ValueError as error:
            return entry, Answer(422, {**INVALID, "message": str(error)})
        matches = [
            (repo, number, row)
            for (repo, number), row in sorted(self._pulls.items())
            if (repo.split("/")[0] == login if login is not None else repo in allowed)
            and _matches_parsed(repo, row, parsed)
        ]
        if parsed[4] is not None:
            field, reverse = parsed[4]
            matches.sort(key=lambda hit: _sort_key(field, hit[2]), reverse=reverse)
        items = [_search_item(repo, number, row) for repo, number, row in matches]
        body = {"total_count": len(items), "incomplete_results": False, "items": items, "search_type": "lexical"}
        return entry, Answer(200, body)


#: GitHub issue-search qualifiers this fake does not model; refused with 422 instead of silently widening results.
UNSUPPORTED_QUALIFIERS = frozenset(
    {
        "archived",
        "assignee",
        "closed",
        "commenter",
        "comments",
        "created",
        "in",
        "interactions",
        "involves",
        "label",
        "language",
        "linked",
        "locked",
        "mentions",
        "merged",
        "milestone",
        "no",
        "org",
        "project",
        "reactions",
        "review",
        "review-requested",
        "reviewed-by",
        "status",
        "team",
        "team-review-requested",
        "updated",
        "user",
    }
)
#: Supported filter qualifiers and sort fields in `/search/issues`.
SUPPORTED_QUALIFIERS = frozenset({"repo", "is", "type", "state", "draft", "author", "head", "base"})
SORT_FIELDS = frozenset({"created", "updated", "comments"})


def _unquote(text: str) -> str:
    """Strip one pair of matching outer single or double quotes from `text`."""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _tokenize_query(query: str) -> list[tuple[str, bool]]:
    """Split a GitHub search query into `(token, quoted)` pairs so quoted colons and `#` terms stay free text."""
    lexer = shlex.shlex(query, posix=False)
    lexer.commenters = ""
    lexer.whitespace_split = True
    try:
        raw = list(lexer)
    except ValueError:
        raw = query.split()
    tokens: list[tuple[str, bool]] = []
    for part in raw:
        unquoted = _unquote(part)
        tokens.append((unquoted, unquoted != part))
    return tokens


def _parse_sort(val: str) -> tuple[str, bool]:
    """Parse a `sort:<field>[-asc|-desc]` qualifier into `(field, reverse)` or raise ValueError."""
    low = val.lower()
    if low.endswith("-asc"):
        field, reverse = low[:-4], False
    elif low.endswith("-desc"):
        field, reverse = low[:-5], True
    else:
        field, reverse = low, True
    if field not in SORT_FIELDS:
        raise ValueError(f"unsupported search qualifier sort:{val}")
    return field, reverse


def _updated_at(row: Mapping[str, Any]) -> float:
    """Latest activity timestamp on pull request `row`: creation, close, comments, reviews, or thread comments."""
    times = [float(row["created"])]
    if row.get("closed_at") is not None:
        times.append(float(row["closed_at"]))
    times.extend(float(c["at"]) for c in row["comments"])
    times.extend(float(r["at"]) for r in row["reviews"])
    times.extend(float(c["at"]) for t in row["threads"] for c in t["comments"])
    return max(times)


def _sort_key(field: str, row: Mapping[str, Any]) -> float:
    """Numeric sort key for one pull request row under `sort:<field>`."""
    if field == "comments":
        return float(len(row["comments"]))
    return _updated_at(row) if field == "updated" else float(row["created"])


def _match_qualifier(key: str, val: str, row: Mapping[str, Any]) -> bool:
    """Evaluate one supported non-`repo` GitHub PR search qualifier; unknown values raise ValueError."""
    low_val = val.lower()
    if (key, low_val) in {("is", "pr"), ("type", "pr")}:
        return True
    if (key, low_val) in {("is", "issue"), ("type", "issue")}:
        return False
    if (key, low_val) in {("is", "open"), ("state", "open")}:
        return row["state"] == "open"
    if (key, low_val) in {("is", "closed"), ("state", "closed")}:
        return row["state"] == "closed"
    if (key, low_val) == ("is", "merged"):
        return bool(row["merged"])
    if (key, low_val) == ("is", "unmerged"):
        return not row["merged"]
    if (key, low_val) in {("is", "draft"), ("draft", "true")}:
        return bool(row["draft"])
    if (key, low_val) == ("draft", "false"):
        return not row["draft"]
    if key == "author":
        return str(row["author"]).lower() == low_val
    if key == "head":
        return row["head"] == val
    if key == "base":
        return row["base"] == val
    raise ValueError(f"unsupported search qualifier {key}:{val}")


ParsedQuery = tuple[set[str], set[str], list[tuple[str, str, bool]], list[str], tuple[str, bool] | None]


def _parse_query(query: str) -> ParsedQuery:
    """Parse `/search/issues` `q` into `(repos, excluded_repos, qualifiers, terms, sort)`, refusing unsupported keys."""
    repos: set[str] = set()
    excluded_repos: set[str] = set()
    qualifiers: list[tuple[str, str, bool]] = []
    terms: list[str] = []
    sort_spec: tuple[str, bool] | None = None
    for token, quoted in _tokenize_query(query):
        if not quoted and ":" in token:
            negated = token.startswith("-")
            body = token[1:] if negated else token
            key, _, raw_val = body.partition(":")
            low_key, val = key.lower(), _unquote(raw_val)
            if low_key == "sort":
                if negated:
                    raise ValueError(f"unsupported search qualifier {token}")
                sort_spec = _parse_sort(val)
                continue
            if low_key == "order" or low_key in UNSUPPORTED_QUALIFIERS:
                raise ValueError(f"unsupported search qualifier {low_key!r}")
            if low_key == "repo":
                (excluded_repos if negated else repos).add(val.lower())
                continue
            if low_key in SUPPORTED_QUALIFIERS:
                # Validate fixed-enum qualifier values up front even when `self._pulls` is empty.
                if low_key in {"is", "type", "state", "draft"}:
                    _match_qualifier(low_key, val, {"state": "open", "merged": False, "draft": False, "author": ""})
                qualifiers.append((low_key, val, negated))
                continue
        terms.append(token.lower())
    return repos, excluded_repos, qualifiers, terms, sort_spec


def _matches_parsed(repo: str, row: Mapping[str, Any], parsed: ParsedQuery) -> bool:
    """Whether pull request `row` in `repo` matches a parsed `/search/issues` query."""
    repos, excluded_repos, qualifiers, terms, _sort = parsed
    low_repo = repo.lower()
    if (repos and low_repo not in repos) or low_repo in excluded_repos:
        return False
    for key, val, negated in qualifiers:
        matched = _match_qualifier(key, val, row)
        if matched if negated else not matched:
            return False
    if not terms:
        return True
    comments = "\n".join(str(comment["body"]) for comment in row["comments"])
    haystack = f"{row['title']}\n{row['body']}\n{comments}".lower()
    return all(term in haystack for term in terms)


def _search_item(repo: str, number: int, row: Mapping[str, Any]) -> dict[str, Any]:
    """One pull request formatted as a `/search/issues` item, matching the recorded search body."""
    created = stamp(row["created"])
    updated = stamp(_updated_at(row))
    closed_at = stamp(row["closed_at"]) if row.get("closed_at") is not None else None
    merged_at = stamp(row["merged_at"]) if row.get("merged_at") is not None else None
    return {
        "url": f"https://api.github.com/repos/{repo}/issues/{number}",
        "repository_url": f"https://api.github.com/repos/{repo}",
        "html_url": f"https://github.com/{repo}/pull/{number}",
        "number": number,
        "title": row["title"],
        "user": {"login": row["author"]},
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
