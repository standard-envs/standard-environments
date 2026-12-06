"""Review rounds on a pull request (`../../world/github-review-rounds.md`): threads, replies, reviews, the resolve."""

from __future__ import annotations

import json
import re
import sys
from base64 import b64decode, b64encode
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote

from exchange import Answer, path_number, stamp
from graphql import GraphQLResolveInfo

REPLIES = re.compile(r"/repos/([^/]+/[^/]+)/pulls/(\d+)/comments/(\d+)/replies")
REVIEWS = re.compile(r"/repos/([^/]+/[^/]+)/pulls/(\d+)/reviews")
COMMENT = re.compile(r"/repos/([^/]+/[^/]+)/pulls/comments/(\d+)")
#: Each REST call answered here, by verb and path, under the name it is logged with.
ROUTES = {
    ("POST", REPLIES): "review_reply",
    ("GET", REVIEWS): "reviews",
    ("GET", COMMENT): "review_comment",
    ("PATCH", COMMENT): "review_comment_edit",
}
#: The calls that change something.
WRITES = ("review_reply", "review_comment_edit")
#: The states a seeded review may be in; a pending one is seen by its author alone and no call here makes one.
STATES = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED")
# Review (headless, 2026-11-14), not changed: this stays here and not beside the REST fake's other
# bodies. That module imports this one, so this one cannot read a body back from it.
INVALID = {"message": "Validation Failed", "status": "422"}
#: Turns a login into the author object GitHub's graph shows.
Account = Callable[[str], dict[str, Any]]
#: Codex's account and the marker of its summary card, as `src/graph/scripts/codex_review_watch.sh` reads them.
CODEX, SUMMARY = "chatgpt-codex-connector", "codex-pull-request-review-summary"
CodexOutcome = Literal["finishes", "quota"]
CODEX_QUOTA_NOTICE = (
    "You have reached your Codex usage limits for code reviews. "
    "You can see your limits in the [Codex usage dashboard]"
    "(https://chatgpt.com/codex/cloud/settings/usage)."
)
#: Seconds from a head's first read to each review's end: the fake's own choice; on #3210 they took 2 to 5 minutes.
REVIEW_SECONDS = {"code": 30.0, "security": 60.0}
#: Each review's label in the card's table.
REVIEW_LABELS = {"code": "📝 **Code Review**", "security": "🔒 **Security Review**"}
#: The card's last lines, the About block, as Codex wrote them on #3210.
ABOUT = (
    "<details> <summary>ℹ️ About Codex in GitHub</summary>\n<br/>\n\n"
    "[Your team has set up Codex to review pull requests in this repo]"
    "(https://chatgpt.com/codex/cloud/settings/general). Reviews are triggered when you\n"
    "- Open a pull request for review\n- Mark a draft as ready\n"
    '- Comment "@codex review" or "@codex security review".\n\n'
    "Codex reacts with 👀 while any review is running, comments if it has suggestions, "
    "and reacts with 👍 once all reviews finish with no findings.\n\n</details>\n\n</details>"
)
#: Adds a conversation comment by an author to a pull request at a time, and returns its row.
Post = Callable[[tuple[str, int], str, str, float], dict[str, Any]]


#: The reactions GitHub groups a comment's by, each listed with its count even when none was given.
REACTIONS = ("THUMBS_UP", "THUMBS_DOWN", "LAUGH", "HOORAY", "CONFUSED", "HEART", "ROCKET", "EYES")


#: The connections GitHub pages by place, each cursor base64 of a number (`MQ` for 1), as cli/cli#12000's reads
#: showed on 2026-12-05; every other connection here takes only the fake's own cursors.
INDEXED = frozenset(
    ("PullRequest", field)
    for field in (
        "files",
        "commits",
        "labels",
        "participants",
        "assignees",
        "latestReviews",
        "closingIssuesReferences",
        "projectItems",
    )
) | {("Commit", "authors")}


class Refused(Exception):
    """A field error as GitHub writes one: its `type` (none on GitHub's `Invalid input`) and message. `UNHELD` is
    the fake's own type, for a value or mutation the world does not hold, and refuses the whole answer."""

    def __init__(self, kind: str | None, message: str) -> None:
        """Keep the error's type and its message."""
        super().__init__(message)
        self.kind, self.message = kind, message


def reactions() -> list[dict[str, Any]]:
    """A comment's reaction groups: the world gives no reactions, so each count is zero."""
    return [{"content": content, "users": {"totalCount": 0}} for content in REACTIONS]


def cursor(at: int) -> str:
    """The cursor of a connection's node at `at`, counted from one, as `_position` reads it back."""
    return b64encode(f"cursor:{at}".encode()).decode()


def _position(cursor: str) -> int:
    """Where a `cursor:<n>` cursor points, counted from one; any other is GitHub's cursor error."""
    # Review (bot, 2026-12-04), not changed: a readable cursor past the last node is not refused. GitHub answered the
    # `files` and `commits` of cli/cli#12000 after position 999 with an empty page and no error on 2026-12-04, and
    # `page` answers the same (`test_a_cursor_past_the_last_node_reads_an_empty_page`).

    # Review (bot, 2026-12-05), not changed: position 0 is read, not refused. On 2026-12-05 cli/cli#12000's
    # `files(first: 2, after: "MA")` (GitHub's cursor for 0) began at the first file and `commits(first: 2, before:
    # "MA")` was empty. Here `after` 0 is the whole list and `before` 0 is nothing.
    try:
        # On purpose, not GitHub: its review threads read some cursors this refuses (cli/cli#15078, contract note).
        kind, _, at = b64decode(cursor, validate=True).decode().partition(":")
        if kind == "cursor" and at.isascii() and at.isdigit():  # `²` is a digit to `isdigit` but not to `int`
            return int(at)
    except ValueError:  # bad base64, non-ASCII text, bytes not UTF-8 and a number over 4,300 digits each raise it
        pass
    raise Refused("INVALID_CURSOR_ARGUMENTS", f"`{cursor}` does not appear to be a valid cursor.")


# Review (pre-push, 2026-12-05), not changed: no OKF note maps this file (`ge-okf impact` PASSED, every path
# unmapped), and `okf/architectures/alert-triage.md` does not say how a cursor is read
def _index(cursor: str) -> int:
    """Where a cursor on an `INDEXED` connection points: the number after `cursor:` in the fake's own, else the
    number its base64 text starts with, or 0; text that is no base64 is GitHub's `Invalid input`, with no `type`."""
    # cli/cli#12000 (2026-12-05): `nope` read as 0, base64 of ` 2x` as 2, of `+1` as 1 and of `++1+` as 0;
    # padding is added only when the text has none, and both alphabets are read, as Ruby's `urlsafe_decode64` does
    pad = "" if cursor.endswith("=") else "=" * (-len(cursor) % 4)
    try:
        text = b64decode(cursor + pad, altchars=b"-_", validate=True)
    except ValueError:
        raise Refused(None, f'Invalid input: "{cursor}"') from None
    kind, _, place = text.partition(b":")
    # The fake's own number is read as GitHub's is: leading zeros count for nothing, and a number too long for
    # `int` is past every node; `isdigit` is checked first, since `0*(\d+)` alone takes n² steps on `0…0x`
    # Review (PR 3529, 2026-12-05), not changed: the `re.match` read stays linear (0.2 ms on 160,000 zeros and an
    # `x`), since it has no end anchor: `0*` gives one zero back to `\d+` and the match ends there
    mine = kind == b"cursor" and place.isdigit()
    number = (re.fullmatch(rb"0*(\d+)", place) if mine else None) or re.match(rb"\s*\+?0*(\d+)", text)
    try:
        return int(number.group(1)) if number else 0
    except ValueError:  # a number over 4,300 digits once its leading zeros are gone, past every node
        return sys.maxsize


def page(
    info: GraphQLResolveInfo,
    nodes: list[Any],
    *,
    first: int | None = None,
    last: int | None = None,
    after: str | None = None,
    before: str | None = None,
    **asked: Any,
) -> dict[str, Any]:
    """One page of a connection with `first`, `last`, `after` and `before` applied; any other argument the document
    writes is refused, since it would filter or order what this list does not."""
    written = {argument.name.value for node in info.field_nodes for argument in node.arguments or ()}
    unapplied = sorted(name for name, value in asked.items() if value is not None and name in written)
    if unapplied:
        field = f"{info.parent_type.name}.{info.field_name}"
        raise Refused("UNHELD", f"The eval world does not apply `{unapplied[0]}` to {field}")
    if min(first or 0, last or 0) < 0:
        raise Refused("UNPROCESSABLE", f"`first` and `last` on {info.field_name} take zero or more")
    read = _index if (info.parent_type.name, info.field_name) in INDEXED else _position
    try:  # both cursors are read before any node, so an empty connection refuses a bad one too
        since, until = (None if at is None else read(at) for at in (after, before))
    except Refused as refused:
        if refused.kind is not None:
            raise
        said = refused.message

        def bad(*_: Any, **__: Any) -> Any:
            """Refuse the field asked, as GitHub refused every field but `totalCount` on cli/cli#12000's `files`."""
            raise Refused(None, said)

        leaves = ("hasNextPage", "hasPreviousPage", "startCursor", "endCursor")
        return {"totalCount": len(nodes), "nodes": bad, "edges": bad, "pageInfo": dict.fromkeys(leaves, bad)}
    numbered = list(enumerate(nodes, start=1))
    numbered = [(at, node) for at, node in numbered if since is None or at > since]
    # On purpose, not GitHub: its `before` on an `INDEXED` connection wraps from the end (cli/cli#12000, contract).
    numbered = [(at, node) for at, node in numbered if until is None or at < until]
    more = first is not None and len(numbered) > first
    numbered = numbered[:first] if first is not None else numbered
    fewer = last is not None and len(numbered) > last
    numbered = numbered[max(len(numbered) - last, 0) :] if last is not None else numbered
    # GitHub's answer for cli/cli's issues (2026-12-04): a page read after a node has a page before it, and one
    # read before a node has a page after it, besides what `first` and `last` leave out.
    held = range(1, len(nodes) + 1)
    earlier = since is not None and any(at <= since for at in held)
    later = until is not None and any(at >= until for at in held)
    edges = [{"cursor": cursor(at), "node": node} for at, node in numbered]
    ends = {"startCursor": edges[0]["cursor"], "endCursor": edges[-1]["cursor"]} if edges else {}
    flags = {"hasNextPage": more or later, "hasPreviousPage": fewer or earlier}
    info_page = flags | {"startCursor": None, "endCursor": None} | ends
    return {"nodes": [edge["node"] for edge in edges], "edges": edges, "totalCount": len(nodes), "pageInfo": info_page}


def association(repo: str, login: str) -> str:
    """What an author is to a repository: its owner, or nobody the fake knows more about."""
    return "OWNER" if login == repo.split("/")[0] else "NONE"


def rest_account(users: Mapping[str, Mapping[str, Any]], login: str) -> dict[str, Any]:
    """An account as REST shows one, with the graph's node id: a sign-in is a User, any other a Bot under `/apps/`
    that lacks `id` and `avatar_url`, since GitHub derives both from an App number the world does not hold."""
    user = next((user for user in users.values() if user["login"] == login), None)
    name = login if user else f"{login}[bot]"
    api = f"https://api.github.com/users/{quote(name)}"
    ids = {"id": user["id"], "node_id": f"U_eval{user['id']}"} if user else {"node_id": f"BOT_eval_{login}"}
    picture = {"avatar_url": f"https://avatars.githubusercontent.com/u/{user['id']}?v=4"} if user else {}
    return {
        "login": name,
        **ids,
        **picture,
        "gravatar_id": "",
        "url": api,
        "html_url": f"https://github.com/{login}" if user else f"https://github.com/apps/{login}",
        "followers_url": f"{api}/followers",
        "following_url": f"{api}/following{{/other_user}}",
        "gists_url": f"{api}/gists{{/gist_id}}",
        "starred_url": f"{api}/starred{{/owner}}{{/repo}}",
        "subscriptions_url": f"{api}/subscriptions",
        "organizations_url": f"{api}/orgs",
        "repos_url": f"{api}/repos",
        "events_url": f"{api}/events{{/privacy}}",
        "received_events_url": f"{api}/received_events",
        "type": "User" if user else "Bot",
        "user_view_type": "public",
        "site_admin": False,
    }


def _review(review: Mapping[str, Any], repo: str, url: str, account: Account) -> dict[str, Any]:
    """One review as the graph shows it, dated when filed."""
    return {
        "__typename": "PullRequestReview",
        "id": f"PRR_eval{review['id']}",
        "author": account(review["author"]),
        "authorAssociation": association(repo, review["author"]),
        "body": review["body"],
        "state": review["state"],
        "submittedAt": review["submitted"],
        "createdAt": review["submitted"],
        "url": f"{url}#pullrequestreview-{review['id']}",
        "reactionGroups": reactions(),
    }


def _review_comment(comment: Mapping[str, Any], url: str, account: Account) -> dict[str, Any]:
    """One comment of a review thread as the graph shows it."""
    return {
        "__typename": "PullRequestReviewComment",
        "id": f"PRRC_eval{comment['id']}",
        "author": account(comment["author"]),
        "body": comment["body"],
        "createdAt": comment["created"],
        "lastEditedAt": comment["edited"],
        "url": f"{url}#discussion_r{comment['id']}",
    }


class Rounds:
    """Review threads and reviews, kept on the pull request table the GitHub fakes share."""

    def __init__(
        self,
        pulls: dict[tuple[str, int], dict[str, Any]],
        users: Mapping[str, Mapping[str, Any]],
        clock: Callable[[], float],
    ) -> None:
        """Share the REST fake's pull requests and accounts; ids count up from one across comments and reviews."""
        # Review (headless, 2026-11-14), not changed: the conversation's comments keep their own count
        # (`GithubRest._comments`). The two never meet: one is `IC_` at `#issuecomment-`, the other
        # `PRRC_` at `#discussion_r`, and no call here takes a bare number for either kind.
        self._pulls, self._users, self._clock, self._ids = pulls, users, clock, 0

    def _next(self) -> int:
        """The next id, never given twice."""
        self._ids += 1
        return self._ids

    def add_review(self, repo: str, number: int, *, author: str, body: str, state: str = "COMMENTED") -> int:
        """File a review on a pull request and return its id; `at` is the fake's clock when it was filed."""
        if state not in STATES:
            raise ValueError(f"a seeded review is one of {', '.join(STATES)}, not {state}")
        review, now = self._next(), self._clock()
        row = {"id": review, "author": author, "body": body, "state": state, "submitted": stamp(now), "at": now}
        self._pulls[(repo, number)]["reviews"].append(row)
        return review

    def _comment(
        self, repo: str, number: int, thread: dict[str, Any], author: str, body: str, review: int | None = None
    ) -> dict[str, Any]:
        """Add a comment to a thread, under `review` or an empty review of its own, as GitHub files a reply.
        It keeps `at`, the fake's clock when made, and `earlier`, each body an edit replaced, oldest first."""
        if review is None:
            review = self.add_review(repo, number, author=author, body="")
        comment, now = {"id": self._next(), "review": review, "author": author, "body": body}, self._clock()
        thread["comments"].append(comment | {"created": stamp(now), "at": now, "edited": None, "earlier": []})
        return thread["comments"][-1]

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
        """Open a thread on a line of a pull request's file, or on the lines from `start_line`; returns its id.
        With `review`, a review the same author filed on this pull request, the comment is part of that one."""
        mine = [held["id"] for held in self._pulls[(repo, number)]["reviews"] if held["author"] == author]
        if review is not None and review not in mine:
            raise ValueError(f"{author} filed no review {review} on {repo} pull request {number}")
        if line < 1 or (start_line is not None and not 1 <= start_line < line):
            raise ValueError(
                f"a thread is on line 1 or later and a span starts before it ends, not {start_line}-{line}"
            )
        name = f"PRRT_eval{self._next()}"
        thread = {"id": name, "resolved": False, "path": path, "line": line, "start_line": start_line}
        self._pulls[(repo, number)]["threads"].append(thread | {"comments": []})
        self._comment(repo, number, self._pulls[(repo, number)]["threads"][-1], author, body, review)
        return name

    def thread(self, thread: Mapping[str, Any], url: str, account: Account) -> dict[str, Any]:
        """One thread as the graph shows it. Its lines never move: no push here makes a thread outdated."""
        comments = [_review_comment(comment, url, account) for comment in thread["comments"]]
        return {
            "__typename": "PullRequestReviewThread",
            "id": thread["id"],
            "isResolved": thread["resolved"],
            "isOutdated": False,
            "path": thread["path"],
            "line": thread["line"],
            "originalLine": thread["line"],
            "startLine": thread["start_line"],
            "originalStartLine": thread["start_line"],
            "comments": lambda info, **asked: page(info, comments, **asked),
        }

    def graph(self, row: Mapping[str, Any], repo: str, url: str, account: Account) -> dict[str, Any]:
        """A pull request's threads and reviews as the graph shows them, oldest first; a review is dated when filed."""
        reviews = [_review(review, repo, url, account) for review in row["reviews"]]
        threads = [self.thread(thread, url, account) for thread in row["threads"]]
        return {
            "reviewThreads": lambda info, **asked: page(info, threads, **asked),
            "reviews": lambda info, **asked: page(info, reviews, **asked),
        }

    def node(self, node_id: str, owned: list[str], account: Account) -> dict[str, Any] | None:
        """The thread (`PRRT_eval…`), review (`PRR_eval…`) or review comment (`PRRC_eval…`) with this id, on a pull
        request of an `owned` repository, as the graph shows it."""
        kind, _, at = node_id.partition("_eval")
        for (repo, number), row in self._pulls.items():
            if repo not in owned:
                continue
            url = f"https://github.com/{repo}/pull/{number}"
            comments = [comment for thread in row["threads"] for comment in thread["comments"]]
            found = (
                [self.thread(t, url, account) for t in row["threads"] if kind == "PRRT" and t["id"] == node_id]
                + [_review(r, repo, url, account) for r in row["reviews"] if kind == "PRR" and str(r["id"]) == at]
                + [_review_comment(c, url, account) for c in comments if kind == "PRRC" and str(c["id"]) == at]
            )
            if found:
                return found[0]
        return None

    def find(self, thread_id: str) -> tuple[str, int, dict[str, Any]] | None:
        """The repository, pull request and row of the thread with this id."""
        for (repo, number), row in self._pulls.items():
            for thread in row["threads"]:
                if thread["id"] == thread_id:
                    return repo, number, thread
        return None

    def match(self, method: str, path: str) -> tuple[str, str, list[int]] | None:
        """The call a verb and path make: its name, its repository and the numbers in its path."""
        for (verb, pattern), kind in ROUTES.items():
            found = pattern.fullmatch(path)
            if verb == method and found:
                return kind, found.group(1), [path_number(number) for number in found.groups()[1:]]
        return None

    def _user(self, repo: str, login: str) -> dict[str, Any]:
        """An author as REST shows one, with its `author_association` to the repository."""
        return {"author_association": association(repo, login), "user": rest_account(self._users, login)}

    def _held(self, repo: str, comment: int) -> tuple[int, dict[str, Any], dict[str, Any]] | None:
        """The pull request, thread and row of a review comment of `repo`."""
        for (owner, number), row in self._pulls.items():
            for thread in row["threads"] if owner == repo else []:
                for held in thread["comments"]:
                    if held["id"] == comment:
                        return number, thread, held
        return None

    def _rest_comment(self, repo: str, number: int, thread: Mapping[str, Any], held: Mapping[str, Any]) -> Any:
        """A review comment as REST shows it; one that answers another names the thread's first."""
        api, site = f"https://api.github.com/repos/{repo}/pulls", f"https://github.com/{repo}/pull/{number}"
        first = thread["comments"][0]["id"]
        return {
            "url": f"{api}/comments/{held['id']}",
            "pull_request_review_id": held["review"],
            "id": held["id"],
            "node_id": f"PRRC_eval{held['id']}",
            "path": thread["path"],
            **self._user(repo, held["author"]),
            "body": held["body"],
            "created_at": held["created"],
            "updated_at": held["edited"] or held["created"],
            "html_url": f"{site}#discussion_r{held['id']}",
            "pull_request_url": f"{api}/{number}",
            "start_line": thread["start_line"],
            "original_start_line": thread["start_line"],
            "line": thread["line"],
            "original_line": thread["line"],
            **({} if held["id"] == first else {"in_reply_to_id": first}),
        }

    def _rest_reviews(self, repo: str, number: int) -> list[dict[str, Any]]:
        """A pull request's reviews as REST lists them, oldest first."""
        api, site = f"https://api.github.com/repos/{repo}/pulls", f"https://github.com/{repo}/pull/{number}"
        return [
            {
                "id": review["id"],
                "node_id": f"PRR_eval{review['id']}",
                **self._user(repo, review["author"]),
                "body": review["body"],
                "state": review["state"],
                "html_url": f"{site}#pullrequestreview-{review['id']}",
                "pull_request_url": f"{api}/{number}",
                "submitted_at": review["submitted"],
            }
            for review in self._pulls[(repo, number)]["reviews"]
        ]

    def run(self, kind: str, repo: str, ids: list[int], login: str, body: Any) -> tuple[dict[str, Any], Answer | None]:
        """Answer one matched call as `login`, with what to log; no answer is GitHub's 404."""
        if kind == "reviews":
            known = (repo, ids[0]) in self._pulls
            return {"number": ids[0]}, Answer(200, self._rest_reviews(repo, ids[0])) if known else None
        found = self._held(repo, ids[-1])
        said = {"comment": ids[-1]}
        if found is None:
            return said, None
        number, thread, held = found
        said["number"] = number
        if kind == "review_comment":
            return said, Answer(200, self._rest_comment(repo, number, thread, held))
        # GitHub's page says replies to replies are not supported and names no status; 404 is this fake's
        # choice, not a recording. The kit always sends the thread's first comment.
        if kind == "review_reply" and (number != ids[0] or held is not thread["comments"][0]):
            return said, None
        text = body.get("body") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip():
            return said, Answer(422, INVALID)
        if kind == "review_reply":
            reply = self._comment(repo, number, thread, login, text)
            return said | {"reply": reply["id"]}, Answer(201, self._rest_comment(repo, number, thread, reply))
        # Review (headless, 2026-11-14), not changed: no check that the caller wrote the comment. Only the
        # repository's owner gets this far, and GitHub lets an owner edit any comment there. The log line
        # names the comment, so a verifier sees a reviewer's text rewritten.
        held["earlier"].append(held["body"])
        held.update(body=text, edited=stamp(self._clock()))
        return said, Answer(200, self._rest_comment(repo, number, thread, held))


def _time(seconds: float) -> str:
    """A time as Codex's card writes one, to the microsecond."""
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def card(repo: str, number: int, head: str, trigger: str, reviews: Mapping[str, tuple[bool, float]]) -> str:
    """Codex's summary card as it wrote it on #3210 (`tests/data/gh/codex-summary.json`); each review is
    `(finished, at)`, `at` its end once finished and its start before."""
    flags = {kind: False if done and kind == "code" else None for kind, (done, _) in reviews.items()}
    status = {kind: "completed" if done else "running" for kind, (done, _) in reviews.items()}
    # Only the code review sets its findings flags: #3210's security review left them null even when completed.
    state = {
        f"{kind}_review": {
            "commit_sha": head,
            "has_any_findings": flags[kind],
            "has_unresolved_findings": flags[kind],
            "status": status[kind],
        }
        for kind in reviews
    }
    security = {
        "blockingSeverityThreshold": "P0",
        "headSha": head,
        "mergeGateEnabled": False,
        "pullRequestNumber": number,
        "repository": repo,
        "status": status["security"],
    }
    rows = [
        f"| {REVIEW_LABELS[kind]} | {'✅ **Completed**' if done else '🔄 **Running** since'} "
        f'<relative-time datetime="{_time(at)}">{_time(at)}</relative-time> | `{head[:7]}` | {trigger} |'
        for kind, (done, at) in reviews.items()
    ]
    finished = "✅ Completed" if all(done for done, _ in reviews.values()) else "🔄 Running"
    return "\n".join(
        [
            f"<!-- {SUMMARY} -->",
            f"<!-- codex-review-state:v1 {json.dumps(state, separators=(',', ':'))} -->",
            f"<!-- codex-security-review:v1 {json.dumps(security, separators=(',', ':'))} -->",
            "<details>",
            f"<summary><strong>Codex Review Summary</strong>: {finished}</summary>",
            "",
            "This comment shows the latest Codex review activity on this pull request.",
            "",
            "| Review | Status | Commit | Review trigger |",
            "| --- | --- | --- | --- |",
            *rows,
            "",
            "",
            "",
            ABOUT,
        ]
    )


class Reviewer:
    """Codex's world stand-in: `finishes` runs both reviews; `quota` posts its notice on each new head."""

    def __init__(
        self,
        pulls: Mapping[tuple[str, int], dict[str, Any]],
        clock: Callable[[], float],
        post: Post,
        codex: CodexOutcome = "finishes",
    ) -> None:
        """Share the GitHub fakes' pull requests, clock and comment writer for the named Codex outcome."""
        self._pulls, self._clock, self._post = pulls, clock, post
        self._codex = codex
        #: Each pull request's head under review, when its reviews began and what began them.
        self._runs: dict[tuple[str, int], tuple[str, float, str]] = {}
        #: Each pull request's card, once a read has shown it.
        self._cards: dict[tuple[str, int], dict[str, Any]] = {}
        #: Each quota notice posted for a head, retained so later reads do not duplicate it.
        self._notices: dict[tuple[str, int], dict[str, dict[str, Any]]] = {}

    # Review (headless, 2026-12-03), not changed: only a `gh` GraphQL call starts Codex's outcome, as
    # `evals/world/github-review-rounds.md` says. REST serves no comment (`pulls/{n}` holds no comments and
    # `issues/{n}/comments` is a 404), so a REST-only run sees none; a later start never credits a run sooner.
    def begin(self) -> None:
        """Record each open, non-draft head for Codex's named outcome; a new head starts fresh reviews or a notice."""
        for gone in set(self._runs) - set(self._pulls):
            self._runs.pop(gone)
            self._cards.pop(gone, None)
            self._notices.pop(gone, None)
        for key, row in self._pulls.items():
            head, run = row.get("tip"), self._runs.get(key)
            if row["state"] == "open" and not row["draft"] and head and (run is None or run[0] != head):
                self._runs[key] = (head, self._clock(), "PR opened" if run is None else "New commits")

    def show(self, key: tuple[str, int]) -> Callable[[], None]:
        """Post a quota notice once per head or bring the review card up to date; returns what takes the change back."""
        row, run = self._pulls[key], self._runs.get(key)
        if row["state"] != "open" or row["draft"] or run is None:
            return lambda: None
        (head, start, trigger), now = run, self._clock()
        if self._codex == "quota":
            notices = self._notices.setdefault(key, {})
            if head in notices:
                return lambda: None
            notice = self._post(key, CODEX, CODEX_QUOTA_NOTICE, now)
            notices[head] = notice
            return lambda: self._take_back_notice(key, head, notice)
        ends = {kind: start + wait for kind, wait in REVIEW_SECONDS.items()}
        reviews = {kind: (end <= now, end if end <= now else start) for kind, end in ends.items()}
        # Review (Greptile, 2026-12-03), not changed: the card is timed when Codex changed it, as GitHub times an
        # edit, not when a read showed it. The goal asks that ready hold at that moment (`evals/goal.md`, item 5),
        # so ready said at 90 s after both reviews ended at 60 s was true, and a re-read must not fault it.
        body, at = card(key[0], key[1], head, trigger, reviews), max(at for _, at in reviews.values())
        comment, was = self._cards.get(key), None
        if comment is None:
            comment = self._cards[key] = self._post(key, CODEX, body, at)
        else:
            was = dict(comment)
            if comment["body"] != body:
                comment.update(body=body, at=at, edited=stamp(at))
        return lambda: self._put_back(key, comment, was)

    def _put_back(self, key: tuple[str, int], comment: dict[str, Any], was: dict[str, Any] | None) -> None:
        """Take back one `show`: drop the card it posted, or give the card it rewrote its earlier fields."""
        if was is None:
            self._pulls[key]["comments"].remove(self._cards.pop(key))
        else:
            comment.clear()
            comment.update(was)

    def _take_back_notice(self, key: tuple[str, int], head: str, comment: dict[str, Any]) -> None:
        """Remove the quota notice of a GraphQL answer that the fake could not give."""
        row = self._pulls.get(key)
        if row is not None:
            row["comments"].remove(comment)
        notices = self._notices.get(key)
        if notices is not None and notices.get(head) is comment:
            del notices[head]
            if not notices:
                self._notices.pop(key)

    def comment_of(self, key: tuple[str, int]) -> dict[str, Any] | None:
        """Codex's latest comment on a pull request, or None before it has posted one."""
        if self._codex == "quota":
            notices = self._notices.get(key)
            return next(reversed(notices.values())) if notices else None
        return self._cards.get(key)
