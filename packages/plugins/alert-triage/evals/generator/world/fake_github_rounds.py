"""Review rounds on a pull request (`../../world/github-review-rounds.md`): threads, replies, reviews, the resolve."""

from __future__ import annotations

import re
from base64 import b64encode
from collections.abc import Callable, Mapping
from typing import Any

from exchange import Answer, path_number, stamp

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


def page(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """A whole connection in one page, as every list here fits one."""
    # Review (bot, 2026-11-14), not changed: `first: 100` and `after:` are not applied, here as in the
    # `gh` half (`graphql_cut.py`, `skip_arguments`). A scenario seeds a handful of rows by hand, never
    # a hundred, and the contract says every list is one page.
    cursor = b64encode(f"cursor:{len(nodes)}".encode()).decode() if nodes else None
    return {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": cursor}}


def association(repo: str, login: str) -> str:
    """What an author is to a repository: its owner, or nobody the fake knows more about."""
    return "OWNER" if login == repo.split("/")[0] else "NONE"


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
        comments = [
            {
                "id": f"PRRC_eval{comment['id']}",
                "author": account(comment["author"]),
                "body": comment["body"],
                "createdAt": comment["created"],
                "lastEditedAt": comment["edited"],
                "url": f"{url}#discussion_r{comment['id']}",
            }
            for comment in thread["comments"]
        ]
        return {
            "id": thread["id"],
            "isResolved": thread["resolved"],
            "isOutdated": False,
            "path": thread["path"],
            "line": thread["line"],
            "originalLine": thread["line"],
            "startLine": thread["start_line"],
            "originalStartLine": thread["start_line"],
            "comments": {"nodes": comments},
        }

    def graph(self, row: Mapping[str, Any], url: str, account: Account) -> dict[str, Any]:
        """A pull request's threads and reviews as the graph shows them, oldest first."""
        reviews = [
            {
                "id": f"PRR_eval{review['id']}",
                "author": account(review["author"]),
                "body": review["body"],
                "state": review["state"],
            }
            for review in row["reviews"]
        ]
        return {
            "reviewThreads": page([self.thread(thread, url, account) for thread in row["threads"]]),
            "reviews": page(reviews),
        }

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
        """An author as REST shows one: a sign-in is a User, any other a Bot whose login ends `[bot]`."""
        held = {"author_association": association(repo, login)}
        for user in self._users.values():
            if user["login"] == login:
                return held | {"user": {"login": login, "id": user["id"], "type": "User"}}
        return held | {"user": {"login": f"{login}[bot]", "type": "Bot"}}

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
