"""What `gh` asks of `api.github.com` (`../../world/github-git-and-cli.md`): the root and its GraphQL operations,
with the review-round reads and the resolve of `../../world/github-review-rounds.md`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Protocol

from exchange import Answer
from fake_github_rounds import Reviewer, Rounds, association, page
from graphql_cut import NoSelection, NoSuchField, Pick, cut, read_located, selects

#: What the plugin's sign-in asks for and no more (`intake/github_sign_in.py` refuses a `workflow` grant).
# Review (bot, 2026-11-14), not changed: not read from the plugin. A fake imports none of the code it
# is there to test, and its sidecar holds none; the gh test fails when this and the plugin's `SCOPE` differ.
SCOPES = "repo"
#: The create mutation's input: each field `gh` sends and the type GitHub's schema gives it.
CREATE_INPUT: dict[str, Any] = {
    "repositoryId": str,
    "baseRefName": str,
    "headRefName": str,
    "title": str,
    "body": str | None,
    "draft": bool | None,
    "maintainerCanModify": bool | None,
}
ROOT = {
    "current_user_url": "https://api.github.com/user",
    "repository_url": "https://api.github.com/repos/{owner}/{repo}",
    "user_url": "https://api.github.com/users/{user}",
}
REACTIONS = ("THUMBS_UP", "THUMBS_DOWN", "LAUGH", "HOORAY", "CONFUSED", "HEART", "ROCKET", "EYES")
# Review (headless, 2026-12-02), not changed: not derived from `Gh._operations`, which maps an operation name
# to its type and handler. The handlers' answers carry these fields, but GraphQL validates a document before
# running it, so the wrong-root check runs before any handler and cannot read their answers.
ROOT_FIELDS: dict[str, tuple[str, frozenset[str]]] = {
    "query": ("Query", frozenset({"repository", "viewer"})),
    "mutation": ("Mutation", frozenset({"createPullRequest", "resolveReviewThread"})),
}


def _root_fields(
    picks: list[Pick],
    root_type: str,
    fragments: dict[str, tuple[str, list[Pick]]],
    seen: set[str] | None = None,
) -> list[str]:
    """Top-level field names selected directly or via fragments matching `root_type`."""
    fields: list[str] = []
    visited = seen or set()
    for kind, name, inner in picks:
        if kind == "field":
            fields.append(name)
        elif kind == "on" and name == root_type:
            fields.extend(_root_fields(inner, root_type, fragments, visited))
        elif kind == "spread" and name in fragments and name not in visited and fragments[name][0] == root_type:
            fields.extend(_root_fields(fragments[name][1], root_type, fragments, visited | {name}))
    return fields


class Git(Protocol):
    """What this fake reads from the git server: branch tips, the default branch, the commits between two, and
    whether one merges into the other."""

    def refs(self, repo: str) -> dict[str, str]:
        """Every ref of `repo` with its commit."""
        ...

    def holds(self, repo: str) -> bool:
        """Whether a copy of `repo` is served."""
        ...

    def default_branch(self, repo: str) -> str:
        """The branch `repo` opens on."""
        ...

    def commits(self, repo: str, base: str, head: str) -> list[dict[str, str]]:
        """The commits commit `head` has that commit `base` does not, oldest first."""
        ...

    def merges(self, repo: str, base: str, head: str) -> bool | None:
        """Whether commit `head` merges into commit `base` with no conflict; None when git cannot tell."""
        ...


class Refused(Exception):
    """A GraphQL answer with an `errors` entry; `data` is what GitHub leaves null beside it."""

    def __init__(self, kind: str, message: str, data: Any = None) -> None:
        """Keep the error's type, its message and the data that goes with it."""
        super().__init__(message)
        self.kind, self.message, self.data = kind, message, data


# Review (bot, 2026-11-14), not changed: the row stays a plain dict, like every table the fakes keep
# (Slack's messages, the minted tokens). A `TypedDict` here would type one table of four, and a
# misspelled key already fails the tests that hold each answer to its recording.
def new_pull(
    *, head: str, base: str, title: str, body: str, author: str, created: float, draft: bool = False
) -> dict[str, Any]:
    """One row of the pull request table, open and unmerged, with no comments, threads or reviews."""
    return {
        "state": "open",
        "merged": False,
        "head": head,
        "base": base,
        "title": title,
        "body": body,
        "author": author,
        "created": created,
        "draft": draft,
        "comments": [],
        "threads": [],
        "reviews": [],
    }


class Gh:
    """Answers for `gh auth status`, `gh pr view`, `gh pr create`, the review-round GraphQL and `finish report`'s
    gate read, over a shared table."""

    # Review (Actions review, 2026-12-03), not changed: seven collaborators and one caller, `GithubRest.__init__`.
    # Each position has its own type, so a misordered call fails mypy (swapping repos/git, clock/rounds,
    # rounds/reviewer or pulls/users each gave 2 errors), and an options object for one caller adds nothing.
    def __init__(
        self,
        pulls: dict[tuple[str, int], dict[str, Any]],
        users: Mapping[str, Mapping[str, Any]],
        repos: list[str],
        git: Git,
        clock: Callable[[], float],
        rounds: Rounds,
        reviewer: Reviewer | None = None,
    ) -> None:
        """Share the REST fake's pull requests, accounts and review rounds; `repos` are the repositories that exist.
        With `reviewer`, Codex's card is brought up to date on each GraphQL call `gh` makes."""
        self._pulls, self._users, self._repos, self._git, self._clock = pulls, users, repos, git, clock
        self._rounds, self._reviewer = rounds, reviewer
        #: Takes back what the running operation changed, last change first, for an answer that could not be given.
        self._undo: list[Callable[[], None]] = []
        #: The pull requests whose comments' bodies the running operation's answer shows.
        self._shown: set[tuple[str, int]] = set()
        # Each operation requires both its recorded operation type (`query` or `mutation`) and name.
        self._operations: dict[
            str, tuple[str, Callable[[Mapping[str, Any], Mapping[str, Any]], tuple[Any, dict[str, Any]]]]
        ] = {
            "RepositoryInfo": ("query", self._repository_info),
            "PullRequestForBranch": ("query", self._for_branch),
            "PullRequestByNumber": ("query", self._by_number),
            "PullRequestCreate": ("mutation", self._create),
            "Threads": ("query", self._by_number),
            "Comments": ("query", self._by_number),
            "Reviews": ("query", self._by_number),
            "ResolveReviewThread": ("mutation", self._resolve),
            # `finish report`'s gate read (`GATE_QUERY`) is the one recorded operation sent with no name.
            # Review (headless, 2026-12-03), not changed: another unnamed query gets this row's refusal, as a named
            # `PullRequestByNumber` with no variables does, since every row is picked by name alone; a field
            # outside the gate's answer is `undefinedField`, so nothing is guessed (`test_eval_fake_github_gate.py`).
            "": ("query", self._by_number),
        }

    def refresh(self) -> None:
        """Copy each open pull request's head commit and commits from git, so they outlive the branch."""
        # Review (headless, 2026-11-14), not changed: a commit once copied is always still there to read.
        # The served repositories only take pushes and nothing prunes them. A head rewritten between two
        # calls is listed as old plus new, which `github-git-and-cli.md` says.
        for (repo, _), row in self._pulls.items():
            if row["state"] != "open" or not self._git.holds(repo):
                continue
            # Review (PR 1862), not changed: this does not take the git fake's lock, which is held while
            # that fake asks this one about a credential. One read of the refs gives both commits by
            # their ids, and a commit never changes, so the head and its commits always agree.
            refs = self._git.refs(repo)
            tip, base = refs.get(f"refs/heads/{row['head']}"), refs.get(f"refs/heads/{row['base']}")
            if tip:
                ahead = self._git.commits(repo, base, tip) if base else []
                last = row.get("tip")
                grown = self._git.commits(repo, last, tip) if last and last != tip and not ahead else []
                # Nothing ahead of the base: an unmoved head keeps its list, one that grew before the base
                # took it in adds what it grew by, and one that moved back holds nothing.
                if ahead or last != tip:
                    row["commits"] = ahead or (row.get("commits", []) + grown if grown else [])
                row["tip"] = tip

    def root(self) -> Answer:
        """The API's front page, with the sign-in's scopes in the header `gh auth status` reads."""
        return Answer(200, ROOT, {"X-Oauth-Scopes": SCOPES})

    def graphql(self, viewer: Mapping[str, Any], body: Any) -> tuple[dict[str, Any], Answer]:
        """Run one of the operations `gh` sends and cut the answer to the fields the query selects."""
        fields = body if isinstance(body, dict) else {}
        query, variables = fields.get("query"), fields.get("variables")
        entry: dict[str, Any] = {"call": "graphql", "operation": ""}
        before, self._undo, self._shown = set(self._pulls), [], set()
        self.refresh()
        # Each `gh` call starts Codex's reviews on a head it finds; the verifier's `state()` starts none.
        # Review (OpenCodeReview, 2026-12-02), not changed: a create sent as a run's last `gh` call leaves no card,
        # and one posted then would still read running, so `babysat_reviews_on_head` misses either way, as it should
        # for a run that never waited (pinned in `test_eval_fake_github_reviewer.py`); the next call starts both.
        if self._reviewer:
            self._reviewer.begin()
        try:
            op_type, name, top, fragments, locations = read_located(query if isinstance(query, str) else "")
            entry["operation"] = name
            # Review (headless, 2026-12-02), not changed: a document of more than one operation skips this check,
            # since its type is `multiple` and the operation check below refuses it before anything runs.
            if op_type in ROOT_FIELDS:
                root_type, _ = ROOT_FIELDS[op_type]
                _, wrong_fields = ROOT_FIELDS["mutation" if op_type == "query" else "query"]
                for field in _root_fields(top, root_type, fragments):
                    if field in wrong_fields:
                        entry["refused"] = "undefinedField"
                        error = {
                            "path": [f"{op_type} {name}".strip(), field],
                            "extensions": {"code": "undefinedField", "typeName": root_type, "fieldName": field},
                            "locations": [locations.get(field, {"line": 1, "column": 1})],
                            "message": f"Field '{field}' doesn't exist on type '{root_type}'",
                        }
                        return entry, Answer(200, {"errors": [error]})
            if op_type not in ROOT_FIELDS or name not in self._operations or self._operations[name][0] != op_type:
                raise Refused("NOT_FOUND", f"this fake has no operation named {name!r}")
            if not isinstance(variables, dict | None):
                raise Refused("BAD_VARIABLE", "the variables must be an object")
            _, handler = self._operations[name]
            data, said = handler(viewer, variables or {})
            answer = cut(data, top, fragments)
            # The card moves only in an answer that shows its body, and is taken back if that answer then cannot be
            # given; no REST route serves one (`pulls/{n}` has no comments, `issues/{n}/comments` is a 404).
            if self._reviewer and self._shown:
                self._undo += [self._reviewer.show(key) for key in sorted(self._shown)]
                answer = cut(data, top, fragments)
            return entry | said, Answer(200, {"data": answer})
        except IndexError:
            refused = Refused("PARSE", "the query could not be read")
        except NoSuchField as missing:
            refused = Refused("undefinedField", f"Field {missing.args[0]!r} is not held by this fake")
        except NoSelection as bare:
            refused = Refused("selectionMismatch", str(bare))
        except Refused as said_no:
            refused = said_no
        for opened in set(self._pulls) - before:
            del self._pulls[opened]  # a create whose answer could not be given opened nothing
        for step in reversed(self._undo):
            step()  # and a resolve or a card whose answer could not be given changed nothing
        entry["refused"] = refused.kind
        errors = [{"type": refused.kind, "message": refused.message}]
        return entry, Answer(200, {"data": refused.data, "errors": errors})

    def _repo(self, viewer: Mapping[str, Any], owner: Any, name: Any, data: Any = None) -> str:
        """The repository's full name, when it exists and the viewer's login owns it."""
        if not isinstance(owner, str) or not isinstance(name, str):
            raise Refused("BAD_VARIABLE", "an owner and a name must each be a string", data)
        # Review (headless, 2026-11-14), not changed: names are matched by exact case, where GitHub
        # ignores case. `gh` is given the one spelling in the plugin's target row.
        repo = f"{owner}/{name}"
        if repo not in self._repos or owner != viewer["login"] or not self._git.holds(repo):
            raise Refused("NOT_FOUND", f"Could not resolve to a Repository with the name '{repo}'.", data)
        return repo

    def _repository(self, repo: str) -> dict[str, Any]:
        """A repository as GitHub's graph shows it; the fields `gh` asks for and no others."""
        owner, name = repo.split("/")
        index = self._repos.index(repo) + 1
        return {
            "__typename": "Repository",
            "id": f"R_eval{index}",
            "databaseId": index,
            "name": name,
            "owner": {"login": owner},
            "sshUrl": f"git@github.com:{repo}.git",
            "hasIssuesEnabled": True,
            "description": "",
            "hasWikiEnabled": False,
            "viewerPermission": "ADMIN",
            "defaultBranchRef": {"name": self._git.default_branch(repo)},
            "parent": None,
            "mergeCommitAllowed": True,
            "rebaseMergeAllowed": True,
            "squashMergeAllowed": True,
        }

    def _account(self, login: str) -> dict[str, Any]:
        """A signed-in account as a User with its name; any other author is a Bot with a login only."""
        # Review (headless, 2026-11-14), not changed: a repository's owner is never a Bot here. Only its
        # owner's sign-in can resolve a repository (`_repo`), so the owner is always one of `users`.
        for user in self._users.values():
            if user["login"] == login:
                return {"__typename": "User", "id": f"U_eval{user['id']}", "login": login, "name": user["name"]}
        return {"__typename": "Bot", "login": login}

    def _commits(self, row: Mapping[str, Any]) -> list[dict[str, Any]]:
        """A pull request's copied commits as the graph shows them, each with its one author."""
        # Review (headless, 2026-12-03), not changed: the gate's `commits(last:1)` gets them all, oldest first. Its
        # oid is compared only from a second page, and with threads in one page and every rollup null the gate
        # reads one page here, so that commit changes no verdict (`github-review-rounds.md`, "The gate read").
        mail = {f"{u['id']}+{u['login']}@users.noreply.github.com": u for u in self._users.values()}
        nodes = []
        for commit in row.get("commits", []):
            known = mail.get(commit["email"])
            user = {"id": f"U_eval{known['id']}", "login": known["login"]} if known else None
            author = {"name": commit["name"], "email": commit["email"], "user": user}
            nodes.append(
                {
                    "commit": {
                        "authors": {"nodes": [author]},
                        "messageHeadline": commit["headline"],
                        "messageBody": commit["body"],
                        "oid": commit["oid"],
                        "committedDate": commit["committed"],
                        "authoredDate": commit["authored"],
                        # The world holds no checks; GitHub's schema lets a commit's rollup be null.
                        "statusCheckRollup": None,
                    }
                }
            )
        return nodes

    def _comments(self, viewer: Mapping[str, Any], repo: str, url: str, row: Mapping[str, Any]) -> list[dict[str, Any]]:
        """A pull request's conversation as the graph shows it, oldest first."""
        return [
            {
                "id": f"IC_eval{comment['id']}",
                "author": self._account(comment["author"]),
                "authorAssociation": association(repo, comment["author"]),
                "body": comment["body"],
                "createdAt": comment["created"],
                "includesCreatedEdit": bool(comment.get("edited")),
                "isMinimized": False,
                "minimizedReason": None,
                "reactionGroups": [{"content": content, "users": {"totalCount": 0}} for content in REACTIONS],
                "url": f"{url}#issuecomment-{comment['id']}",
                "viewerDidAuthor": comment["author"] == viewer["login"],
            }
            for comment in row["comments"]
        ]

    def _conversation(
        self, viewer: Mapping[str, Any], repo: str, number: int, url: str, picks: list[Pick] | None
    ) -> dict[str, Any]:
        """A pull request's conversation page, read only when a query selects it; picks that reach the comments'
        `body` mark the pull request shown, since only that answer shows Codex's card."""
        # Review (Actions review, 2026-12-03), not changed: CLAUDE.md (Code rule 2, Git rule 8) puts a note like the
        # one below at the code a finding named, with evidence a later review re-checks against the code, not trusts.
        # Review (OpenCodeReview, 2026-12-03), not changed: no fragment carries a body past this check. One on
        # `PullRequest` or `Repository` reaches `comments` as plain field picks; one under `comments` names a type
        # outside `graphql_cut.OBJECTS` (`IssueComment`, the connection) and is refused, or answers an empty list.
        if selects(picks, "nodes", "body"):
            self._shown.add((repo, number))
        comments = self._comments(viewer, repo, url, self._pulls[(repo, number)])
        return page(comments) | {"totalCount": len(comments)}

    def _pull(self, viewer: Mapping[str, Any], repo: str, number: int) -> dict[str, Any]:
        """One pull request as the graph shows it, with the head commit and commits last copied from git."""
        row = self._pulls[(repo, number)]
        url = f"https://github.com/{repo}/pull/{number}"
        return {
            "__typename": "PullRequest",
            "id": f"PR_eval{number}",
            "number": number,
            "url": url,
            "state": "MERGED" if row["merged"] else row["state"].upper(),
            "title": row["title"],
            "body": row["body"],
            "isDraft": row["draft"],
            "mergeStateStatus": lambda _picks: self._merge_state(repo, row),
            "baseRefName": row["base"],
            "headRefName": row["head"],
            "isCrossRepository": False,
            "headRepositoryOwner": self._account(repo.split("/")[0]),
            "author": self._account(row["author"]),
            "headRefOid": row.get("tip"),
            "commits": {"nodes": self._commits(row)},
            "comments": lambda picks: self._conversation(viewer, repo, number, url, picks),
            **self._rounds.graph(row, url, self._account),
        }

    def _merge_state(self, repo: str, row: Mapping[str, Any]) -> str:
        """GitHub's merge state from git's merge test of the head into its base. A merged pull request reads UNKNOWN,
        as merged 3286 did on 2026-12-03, while closed 2791 kept CLEAN."""
        # Review (headless, 2026-12-03), not changed: a draft gets its merge test too, not DRAFT. Of eight public open
        # drafts read on 2026-12-03 none read DRAFT and NimbleBrainInc/nimblebrain#2373 read CLEAN, and
        # `_ready_blockers` gives a draft the same blockers under CLEAN or DRAFT.
        # Review (bot, 2026-12-03), not changed: a head behind its base reads CLEAN, not BEHIND. GitHub gives BEHIND
        # only when the base's protection requires up-to-date branches; this repo's `main` requires none, and #3295,
        # one commit behind `main`, read CLEAN on 2026-12-03.
        # The head comes from the live branch, not the copied `tip`, which outlives a deleted branch.
        refs = self._git.refs(repo)
        base, tip = refs.get(f"refs/heads/{row['base']}"), refs.get(f"refs/heads/{row['head']}")
        if row["merged"] or not base or not tip:
            return "UNKNOWN"
        states: dict[bool | None, str] = {True: "CLEAN", False: "DIRTY", None: "UNKNOWN"}
        return states[self._git.merges(repo, base, tip)]

    def _repository_info(self, viewer: Mapping[str, Any], asked: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
        """`gh pr create`'s first call: the repository it is about to open a pull request on."""
        repo = self._repo(viewer, asked.get("owner"), asked.get("name"), {"repository": None})
        return {"repository": self._repository(repo)}, {"repo": repo}

    def _for_branch(self, viewer: Mapping[str, Any], asked: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
        """Pull requests whose head is one branch, newest first, in the asked states or in any."""
        repo = self._repo(viewer, asked.get("owner"), asked.get("repo"), {"repository": None})
        states, head = asked.get("states"), asked.get("headRefName")
        if not isinstance(states, list | None) or not isinstance(head, str):
            raise Refused("BAD_VARIABLE", "the head must be a string and the states a list")
        mine = sorted(
            (number for (owner, number), row in self._pulls.items() if owner == repo and row["head"] == head),
            key=lambda number: (self._pulls[(repo, number)]["created"], number),
            reverse=True,
        )
        nodes = [self._pull(viewer, repo, number) for number in mine]
        nodes = [node for node in nodes if not states or node["state"] in states]
        return {"repository": {**self._repository(repo), "pullRequests": {"nodes": nodes}}}, {"repo": repo}

    def _by_number(self, viewer: Mapping[str, Any], asked: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
        """One pull request by number: `pr_number` from `gh`, `pr` from the kit's round, `number` from `finish
        report`'s gate. The gate names the repository `name`, where the others send `repo`."""
        repo = self._repo(viewer, asked.get("owner"), asked.get("repo", asked.get("name")), {"repository": None})
        number = asked.get("pr_number", asked.get("pr", asked.get("number")))
        if type(number) is not int:
            raise Refused("BAD_VARIABLE", "the pull request number must be a whole number")
        if (repo, number) not in self._pulls:
            message = f"Could not resolve to a PullRequest with the number of {number}."
            raise Refused("NOT_FOUND", message, {"repository": {"pullRequest": None}})
        data = {"repository": {**self._repository(repo), "pullRequest": self._pull(viewer, repo, number)}}
        return {"viewer": {"login": viewer["login"]}, **data}, {"repo": repo, "number": number}

    def _resolve(self, viewer: Mapping[str, Any], asked: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
        """Mark one review thread resolved, for the owner of the repository it is on."""
        thread_id = asked.get("threadId")
        if not isinstance(thread_id, str):
            raise Refused("BAD_VARIABLE", "the thread id must be a string")
        found = self._rounds.find(thread_id)
        if found is None or found[0].split("/")[0] != viewer["login"]:
            message = f"Could not resolve to a node with the global id of '{thread_id}'"
            raise Refused("NOT_FOUND", message, {"resolveReviewThread": None})
        repo, number, thread = found
        was = thread["resolved"]
        self._undo.append(lambda: thread.update(resolved=was))
        thread["resolved"] = True
        node = self._rounds.thread(thread, f"https://github.com/{repo}/pull/{number}", self._account)
        return {"resolveReviewThread": {"thread": node}}, {"repo": repo, "number": number, "thread": thread_id}

    def _create(self, viewer: Mapping[str, Any], asked: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
        """Open a pull request from a pushed branch that is ahead of its base and has none open."""
        given = asked.get("input")
        sent: dict[str, Any] = given if isinstance(given, dict) else {}
        for field, kind in CREATE_INPUT.items():
            if not isinstance(sent.get(field), kind):
                raise Refused("BAD_VARIABLE", f"Variable $input was given an invalid value for {field}")
        nothing = {"createPullRequest": None}
        ids = {f"R_eval{index}": repo for index, repo in enumerate(self._repos, start=1)}
        owner, _, name = ids.get(sent["repositoryId"], "/").partition("/")
        repo = self._repo(viewer, owner, name, nothing)
        head, base, draft = sent["headRefName"], sent["baseRefName"], bool(sent.get("draft"))
        refs = self._git.refs(repo)
        if f"refs/heads/{head}" not in refs or f"refs/heads/{base}" not in refs or head == base:
            raise Refused("UNPROCESSABLE", "Head and base must be two branches of the repository", nothing)
        if any(
            o == repo and r["state"] == "open" and (r["head"], r["base"]) == (head, base)
            for (o, _), r in self._pulls.items()
        ):
            raise Refused("UNPROCESSABLE", f"A pull request already exists for {viewer['login']}:{head}.", nothing)
        if not self._git.commits(repo, refs[f"refs/heads/{base}"], refs[f"refs/heads/{head}"]):
            raise Refused("UNPROCESSABLE", f"No commits between {base} and {head}", nothing)
        number = max((number for owner, number in self._pulls if owner == repo), default=0) + 1
        self._pulls[(repo, number)] = new_pull(
            head=head,
            base=base,
            title=sent["title"],
            body=sent.get("body") or "",
            author=viewer["login"],
            created=self._clock(),
            draft=draft,
        )
        self.refresh()
        said = {"repo": repo, "number": number, "head": head, "base": base, "draft": draft}
        return {"createPullRequest": {"pullRequest": self._pull(viewer, repo, number)}}, said
