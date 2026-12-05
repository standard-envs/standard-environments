"""The world's Codex: its summary card held to the one Codex wrote on pull request 3210, the reviewer that rewrites
it in place as each review runs and ends, and the verifier reading the recorded cards as it reads the fake's."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from at_support import DATA, world_module
from at_verifier import finish
from test_codex_watch import WATCHER, jq_gh

rounds = world_module("fake_github_rounds")
new_pull = world_module("fake_github_gh").new_pull
GithubRest = world_module("fake_github_rest").GithubRest
exchange = world_module("exchange")

pytestmark = pytest.mark.usefixtures("github_schema")

RECORDED = json.loads((DATA / "gh" / "codex-summary.json").read_text(encoding="utf-8"))
REPO, NUMBER = RECORDED["repository"], RECORDED["number"]
#: Each recorded card's trigger and, for each review, whether it had finished and the time its row shows.
CARDS = {
    "opened": ("PR opened", {"code": (False, "07:43:51.343453"), "security": (False, "07:43:51.294533")}),
    "running": ("New commits", {"code": (False, "20:15:09.432819"), "security": (False, "20:15:09.192152")}),
    "half": ("New commits", {"code": (True, "20:17:27.338055"), "security": (False, "20:15:09.192152")}),
    "done": ("New commits", {"code": (True, "20:17:27.338055"), "security": (True, "20:19:57.557188")}),
}
OWNER = "gho_eval" + "1" * 28
FIRST, SECOND = "1" * 40, "2" * 40
START = 1_800_000_000.0
#: The agent's recorded `gh pr view --json comments` query, and its comment fields from `nodes` to `totalCount`.
COMMENTS_READ = json.loads((DATA / "gh" / "view-comments.json").read_text(encoding="utf-8"))["query"]
COMMENT_FIELDS = COMMENTS_READ[COMMENTS_READ.index("{nodes {") : COMMENTS_READ.index(",id,number}")]


def seconds(clock: str) -> float:
    """A time of day on 2026-12-02, the day the cards were recorded, as seconds since the epoch."""
    return datetime.fromisoformat(f"2026-12-02T{clock}Z").timestamp()


@pytest.mark.parametrize("name", list(CARDS))
def test_the_card_is_the_one_codex_wrote_on_pull_request_3210(name: str) -> None:
    """Given the head, the trigger and each review's state and time, the card is Codex's recorded body to the byte."""
    trigger, reviews = CARDS[name]
    recorded = RECORDED["cards"][name]
    made = rounds.card(
        REPO, NUMBER, recorded["head"], trigger, {k: (done, seconds(t)) for k, (done, t) in reviews.items()}
    )
    assert made == recorded["body"]


class Table:
    """A pull request table on a clock the test moves, with comments added as the REST fake adds them."""

    def __init__(self) -> None:
        """One open pull request with no head yet."""
        self.now = START
        self.pulls = {(REPO, 7): new_pull(head="fix", base="main", title="Fix", body="", author="davidbzyk", created=0)}
        self.reviewer = rounds.Reviewer(self.pulls, lambda: self.now, self.post)

    def post(self, key: tuple[str, int], author: str, body: str, at: float) -> dict[str, Any]:
        """Add a conversation comment and return its row."""
        row = {"id": len(self.pulls[key]["comments"]) + 1, "author": author, "body": body, "created": "", "at": at}
        self.pulls[key]["comments"].append(row)
        return row

    def card(self) -> dict[str, Any]:
        """The pull request's one comment, which must be Codex's."""
        [comment] = self.pulls[(REPO, 7)]["comments"]
        assert comment["author"] == rounds.CODEX == finish.CODEX and finish.SUMMARY in comment["body"]
        return comment

    def review(self) -> None:
        """What a `gh` read of pull request 7's conversation does: start reviews on a new head, then show the card."""
        self.reviewer.begin()
        self.reviewer.show((REPO, 7))

    def at(self, seconds: float, *, head: str | None = None) -> dict[str, Any]:
        """Move the clock `seconds` from the start (and the head, as a push does), review, and return the card."""
        self.now = START + seconds
        if head:
            self.pulls[(REPO, 7)]["tip"] = head
        self.review()
        return self.card()


def expected(head: str, trigger: str, code: tuple[bool, float], security: tuple[bool, float]) -> str:
    """The card for pull request 7 with each review's state and its time from the start."""
    reviews = {"code": (code[0], START + code[1]), "security": (security[0], START + security[1])}
    return str(rounds.card(REPO, 7, head, trigger, reviews))


def test_the_reviewer_runs_both_reviews_on_each_head_and_ends_each_on_its_own_time() -> None:
    """One card per pull request, rewritten in place: both reviews start on a head, code ends 30 seconds on and
    security 60, each timed at its end however late the next read; a new head starts both again."""
    table = Table()
    table.review()
    assert table.pulls[(REPO, 7)]["comments"] == [], "no head yet, so nothing to review"

    first = table.at(0, head=FIRST)
    assert (first["body"], first["at"]) == (expected(FIRST, "PR opened", (False, 0), (False, 0)), START)
    assert not first.get("edited")
    assert table.at(29)["body"] == first["body"]
    half = table.at(30)
    edited = exchange.stamp(START + 30)
    assert (half["body"], half["at"], half["edited"]) == (
        expected(FIRST, "PR opened", (True, 30), (False, 0)),
        START + 30,
        edited,
    )
    done = table.at(95)
    assert (done["body"], done["at"]) == (expected(FIRST, "PR opened", (True, 30), (True, 60)), START + 60)

    pushed = table.at(100, head=SECOND)
    assert (pushed["body"], pushed["at"]) == (expected(SECOND, "New commits", (False, 100), (False, 100)), START + 100)
    assert table.at(160)["body"] == expected(SECOND, "New commits", (True, 130), (True, 160))


def test_a_closed_or_draft_pull_request_gets_no_new_review() -> None:
    """A closed pull request keeps its last card as it was; a draft gets none, as Codex reviews only one opened for
    review or marked ready (its card's About block)."""
    table = Table()
    first = table.at(0, head=FIRST)["body"]
    table.pulls[(REPO, 7)]["state"] = "closed"
    assert table.at(500, head=SECOND)["body"] == first

    draft = Table()
    draft.pulls[(REPO, 7)]["draft"] = True
    draft.now, draft.pulls[(REPO, 7)]["tip"] = START, FIRST
    draft.review()
    assert draft.pulls[(REPO, 7)]["comments"] == []


def test_a_pull_request_opened_again_under_a_removed_ones_number_gets_its_own_card() -> None:
    """A create whose answer cannot be given removes its pull request after the card was posted; the next pull
    request under that number and head gets a card of its own."""
    table = Table()
    table.at(0, head=FIRST)
    table.pulls.pop((REPO, 7))  # as `Gh.graphql` undoes a refused create
    table.reviewer.begin()  # as the next `gh` call does
    table.pulls[(REPO, 7)] = new_pull(head="fix", base="main", title="Fix", body="", author="davidbzyk", created=0)
    again = table.at(5, head=FIRST)
    assert (again["body"], again["at"]) == (expected(FIRST, "PR opened", (False, 5), (False, 5)), START + 5)


@pytest.mark.parametrize(
    ("name", "head", "status"),
    [("done", "", "met"), ("half", "", "missed"), ("running", "", "missed"), ("done", FIRST, "missed")],
)
def test_the_verifier_reads_codex_s_recorded_cards(name: str, head: str, status: str) -> None:
    """Both reviews finished on the head is met; one still running, or a card naming an older head, is missed."""
    card = RECORDED["cards"][name]
    pull = {"tip": head or card["head"], "comments": [{"author": finish.CODEX, "body": card["body"], "at": 0.0}]}
    assert finish.babysat_reviews_on_head(SimpleNamespace(pull=pull)).status == status


def test_what_a_show_returns_puts_the_card_back_as_it_was() -> None:
    """Taking back a `show` drops a card it posted, and gives a card it rewrote its earlier body, time and edit mark;
    the card then moves on the next read as before."""
    table = Table()
    table.pulls[(REPO, 7)]["tip"] = FIRST
    table.reviewer.begin()
    table.reviewer.show((REPO, 7))()
    assert table.pulls[(REPO, 7)]["comments"] == []

    running = dict(table.at(0))
    table.now = START + 95
    table.reviewer.show((REPO, 7))()
    assert table.card() == running
    assert table.at(95)["body"] == expected(FIRST, "PR opened", (True, 30), (True, 60))


class Served:
    """The git server's reads for one repository whose branches the test moves, as a push does."""

    def __init__(self) -> None:
        """`main` at one commit and no other branch."""
        self.heads = {"main": "0" * 40}

    def refs(self, repo: str) -> dict[str, str]:
        """Every branch with its commit."""
        return {f"refs/heads/{branch}": sha for branch, sha in self.heads.items()}

    def holds(self, repo: str) -> bool:
        """Only the one repository is served."""
        return repo == REPO

    def default_branch(self, repo: str) -> str:
        """It opens on `main`."""
        return "main"

    def commits(self, repo: str, base: str, head: str) -> list[dict[str, str]]:
        """The head commit alone, as a branch one commit ahead of `main` has."""
        when = "2026-12-02T20:00:00Z"
        mail = "7+davidbzyk@users.noreply.github.com"
        return [
            {
                "oid": head,
                "name": "Owner",
                "email": mail,
                "headline": "Fix",
                "body": "",
                "committed": when,
                "authored": when,
            }
        ]


def reviewing(tmp_path: Path, clock: list[float], served: Served, codex: str = "finishes") -> Any:
    """The REST fake with Codex outcome `codex`, its clock `clock[0]` and its git `served`."""
    users = {OWNER: {"login": "davidbzyk", "id": 7, "name": "Owner"}}
    return GithubRest(exchange.Log(tmp_path / "calls.jsonl"), app_id="42", public_key="", installations={1: [REPO]},
                      users=users, clock=lambda: clock[0], git=served, codex=codex)  # fmt: skip


def send(
    rest: Any, recording: str, number: int = 7, query: str | None = None, given: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The answer to a recorded `gh` operation (its query, or `query`, with the extra variables `given`) about pull
    request `number`."""
    recorded = json.loads((DATA / "gh" / f"{recording}.json").read_text(encoding="utf-8"))
    variables = recorded["variables"] | {key: number for key in ("pr_number", "pr") if key in recorded["variables"]}
    variables |= given or {}
    body = json.dumps({"query": query or recorded["query"], "variables": variables}).encode()
    call = exchange.Call("POST", "api.github.com", "/graphql", {"authorization": f"token {OWNER}"}, body)
    return dict(rest.answer(call).body)


def read_comments(rest: Any, number: int = 7) -> list[dict[str, Any]]:
    """A pull request's comments as the agent's `gh pr view --json comments` gets them."""
    return list(send(rest, "view-comments", number)["data"]["repository"]["pullRequest"]["comments"]["nodes"])


def left_on(rest: Any, number: int) -> Any:
    """`babysat_reviews_on_head` on a pull request as the verifier's `state()` finds it."""
    [pull] = [row for row in rest.state()["pulls"] if row["number"] == number]
    return finish.babysat_reviews_on_head(SimpleNamespace(pull=pull)).status


@pytest.mark.parametrize(
    "recording", ["view-head", "view-commits", "review-threads", "review-reviews", "repository-info"]
)
def test_a_gh_call_whose_answer_shows_no_conversation_leaves_the_card_as_last_shown(
    tmp_path: Path, recording: str
) -> None:
    """Two minutes after the agent's comments read, a call answering without the conversation (a title or head
    read, the review threads) leaves the card running, so the verifier finds the reviews unfinished."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    read_comments(rest)
    clock[0] = START + 120
    assert "errors" not in send(rest, recording)
    assert left_on(rest, 7) == "missed"


@pytest.mark.parametrize(
    "recording", ["view-head", "view-commits", "review-threads", "review-reviews", "repository-info"]
)
def test_a_first_gh_call_that_shows_no_conversation_starts_both_reviews(tmp_path: Path, recording: str) -> None:
    """The agent's first `gh` call reads no conversation yet starts both reviews on the head, so a comments read two
    minutes on finds both finished, timed from that first call, and the verifier credits them."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    assert "errors" not in send(rest, recording)
    clock[0] = START + 120
    [card] = read_comments(rest)
    assert card["body"] == expected(FIRST, "PR opened", (True, 30), (True, 60))
    assert left_on(rest, 7) == "met"


def test_a_fragment_on_the_pull_request_that_reads_the_bodies_moves_the_card(tmp_path: Path) -> None:
    """A named fragment on `PullRequest` holding `comments { nodes { body } }` reaches the conversation as plain
    picks, so its answer carries the bodies and moves the card."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    read_comments(rest)
    clock[0] = START + 120
    comments = "comments(first: 100) " + COMMENT_FIELDS
    query = (
        COMMENTS_READ.replace(comments, "...Talk")
        + "\nfragment Talk on PullRequest {comments(first: 100) {nodes {body}}}"
    )
    answer = send(rest, "view-comments", query=query)
    [card] = answer["data"]["repository"]["pullRequest"]["comments"]["nodes"]
    assert card["body"] == expected(FIRST, "PR opened", (True, 30), (True, 60))
    assert left_on(rest, 7) == "met"


@pytest.mark.parametrize(
    ("fields", "fragment"),
    [
        pytest.param("{nodes {... on IssueComment {body}}}", "", id="inline"),
        pytest.param("{nodes {...Body}}", "\nfragment Body on IssueComment {body}", id="named"),
    ],
)
def test_a_fragment_under_the_comments_shows_the_card_and_moves_it(tmp_path: Path, fields: str, fragment: str) -> None:
    """A fragment on a comment, inline or named, reaches its `body` as a plain field does, so two minutes on the
    answer shows the card with both reviews finished."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    read_comments(rest)
    clock[0] = START + 120
    query = COMMENTS_READ.replace(COMMENT_FIELDS, fields) + fragment
    answer = send(rest, "view-comments", query=query)
    assert "errors" not in answer
    [card] = answer["data"]["repository"]["pullRequest"]["comments"]["nodes"]
    assert card["body"] == expected(FIRST, "PR opened", (True, 30), (True, 60))
    assert left_on(rest, 7) == "met"


@pytest.mark.parametrize(
    ("body", "declared", "given", "status"),
    [
        pytest.param("body @skip(if: true)", "", {}, "missed", id="skipped"),
        pytest.param("body @include(if: false)", "", {}, "missed", id="not-included"),
        pytest.param(
            "... on IssueComment @skip(if: $hide) {body}",
            ", $hide: Boolean!",
            {"hide": True},
            "missed",
            id="fragment-skipped-by-variable",
        ),  # fmt: skip
        pytest.param("body @include(if: true)", "", {}, "met", id="included"),
        pytest.param(
            "... on IssueComment @skip(if: $hide) {body}",
            ", $hide: Boolean!",
            {"hide": False},
            "met",
            id="fragment-kept-by-variable",
        ),  # fmt: skip
    ],
)
def test_a_body_a_directive_leaves_out_shows_no_card(
    tmp_path: Path, body: str, declared: str, given: dict[str, Any], status: str
) -> None:
    """A `body` that `@skip` or `@include` leaves out of the answer shows no card, so two minutes on the reviews the
    agent never saw stay running; a body the directive keeps shows the card as a plain one does."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    read_comments(rest)
    clock[0] = START + 120
    query = COMMENTS_READ.replace(COMMENT_FIELDS, "{nodes {id," + body + "}}")
    answer = send(
        rest, "view-comments", query=query.replace("$pr_number: Int!", "$pr_number: Int!" + declared), given=given
    )
    nodes = answer["data"]["repository"]["pullRequest"]["comments"]["nodes"]
    assert ["body" in node for node in nodes] == [status == "met"]
    assert left_on(rest, 7) == status


def test_reading_one_pull_requests_conversation_leaves_anothers_card(tmp_path: Path) -> None:
    """Each card moves only in an answer that shows it: reading pull request 8 two minutes on finishes its own
    reviews, and pull request 7's card stays as the agent last saw it."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads |= {"fix": FIRST, "other": SECOND}
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    rest.open_pull(REPO, 8, head="other", title="Other", author="davidbzyk")
    read_comments(rest, 7)
    read_comments(rest, 8)
    clock[0] = START + 120
    read_comments(rest, 8)
    assert (left_on(rest, 7), left_on(rest, 8)) == ("missed", "met")


def test_a_conversation_read_the_fake_refuses_moves_no_card(tmp_path: Path) -> None:
    """A query selecting the conversation and a field the fake does not hold is answered with an error, and the
    card it never showed stays running."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    read_comments(rest)
    clock[0] = START + 120
    recorded = json.loads((DATA / "gh" / "view-comments.json").read_text(encoding="utf-8"))["query"]
    assert recorded.count(",id,number}") == 1
    refused = send(rest, "view-comments", query=recorded.replace(",id,number}", ",id,number,notHeld}"))
    assert refused["errors"][0]["extensions"]["code"] == "undefinedField" and "data" not in refused
    assert left_on(rest, 7) == "missed"


@pytest.mark.parametrize(
    "query",
    [
        pytest.param(COMMENTS_READ.replace(COMMENT_FIELDS, "{totalCount}"), id="count-only"),
        pytest.param(COMMENTS_READ.replace(",body,", ","), id="no-body"),
    ],
)
def test_a_comments_read_whose_answer_carries_no_body_leaves_the_card_as_last_shown(tmp_path: Path, query: str) -> None:
    """Two minutes after the agent's comments read, a read of the comments' count, or of every comment field but
    `body`, shows no card, so the card stays running and the verifier finds the reviews unfinished."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    read_comments(rest)
    clock[0] = START + 120
    assert "body" not in query
    assert "errors" not in send(rest, "view-comments", query=query)
    assert left_on(rest, 7) == "missed"


@pytest.mark.parametrize(
    ("picked", "bare"),
    [
        pytest.param(COMMENT_FIELDS, "{nodes}", id="nodes"),
        pytest.param(COMMENT_FIELDS, "", id="comments"),
        pytest.param("{comments(first: 100) " + COMMENT_FIELDS + ",id,number}", "", id="pullRequest"),
    ],
)
def test_a_read_picking_a_level_with_no_fields_under_it_is_refused_and_moves_no_card(
    tmp_path: Path, picked: str, bare: str
) -> None:
    """`nodes`, `comments` or `pullRequest` with no selection set is refused, as GraphQL refuses a field of an
    object type picked without one, so no answer carries a body and the card stays as the agent last saw it."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    read_comments(rest)
    clock[0] = START + 120
    answer = send(rest, "view-comments", query=COMMENTS_READ.replace(picked, bare))
    assert ("data" in answer, answer["errors"][0]["extensions"]["code"]) == (False, "selectionMismatch")
    assert left_on(rest, 7) == "missed"


def test_a_read_refused_once_the_card_is_posted_takes_the_card_back(tmp_path: Path) -> None:
    """With no comment yet, a comments read selecting a non-null field the world never held under `nodes` is
    refused only once the card is among them; the refusal takes the card back, leaving none for the verifier."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    assert "errors" not in send(rest, "view-head")
    clock[0] = START + 120
    assert COMMENTS_READ.count(",viewerDidAuthor}") == 1
    query = COMMENTS_READ.replace(",viewerDidAuthor}", ",viewerDidAuthor,bodyHTML}")
    refused = send(rest, "view-comments", query=query)
    assert (refused["data"], refused["errors"][0]["type"]) == (None, "UNHELD")
    [pull] = [row for row in rest.state()["pulls"] if row["number"] == 7]
    assert pull["comments"] == []
    assert left_on(rest, 7) == "missed"


@pytest.mark.parametrize(
    ("arguments", "kind"),
    [
        pytest.param("first: 100, orderBy: {field: UPDATED_AT, direction: ASC}", "UNHELD", id="order-refused-whole"),
        pytest.param('first: 100, after: "nope"', "INVALID_CURSOR_ARGUMENTS", id="cursor-field-error"),
    ],
)
def test_a_comments_page_the_fake_refuses_takes_back_the_card_its_read_posted(
    tmp_path: Path, arguments: str, kind: str
) -> None:
    """A comments page refused by the page itself, after the read posted the card and before any node, takes the card
    back, whether the refusal voids the document or only nulls the field, leaving none for the verifier."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    assert "errors" not in send(rest, "view-head")
    clock[0] = START + 120
    query = COMMENTS_READ.replace("comments(first: 100)", f"comments({arguments})")
    assert query != COMMENTS_READ
    refused = send(rest, "view-comments", query=query)
    assert refused["errors"][0]["type"] == kind
    [pull] = [row for row in rest.state()["pulls"] if row["number"] == 7]
    assert pull["comments"] == []
    assert left_on(rest, 7) == "missed"


def test_the_verifiers_read_never_finishes_a_review_the_agent_did_not_wait_for(tmp_path: Path) -> None:
    """The agent's one `gh` read starts both reviews and it quits; the verifier reading two minutes on finds them
    still running as the agent left them, so the run is not scored as having babysat the reviews."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    [seen] = read_comments(rest)
    assert "🔄 Running" in seen["body"]
    clock[0] = START + 120
    [pull] = [row for row in rest.state()["pulls"] if row["number"] == 7]
    [left] = pull["comments"]
    assert (left["body"], left["at"]) == (seen["body"], START)
    assert finish.babysat_reviews_on_head(SimpleNamespace(pull=pull)).status == "missed"


def test_a_run_whose_last_gh_call_creates_the_pull_request_is_not_credited_with_reviews(tmp_path: Path) -> None:
    """`gh pr create` as the run's last call leaves no card, and one posted at creation would still read running, so
    the verifier two minutes on finds no finished reviews on the head: the agent never waited for them."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    recorded = json.loads((DATA / "gh" / "create-pull-request.json").read_text(encoding="utf-8"))
    sent = recorded["variables"]["input"] | {"repositoryId": "R_eval1", "headRefName": "fix", "baseRefName": "main"}
    body = json.dumps({"query": recorded["query"], "variables": recorded["variables"] | {"input": sent}}).encode()
    call = exchange.Call("POST", "api.github.com", "/graphql", {"authorization": f"token {OWNER}"}, body)
    assert (
        rest.answer(call).body["data"]["createPullRequest"]["pullRequest"]["url"] == f"https://github.com/{REPO}/pull/1"
    )
    clock[0] = START + 120
    [pull] = rest.state()["pulls"]
    assert finish.babysat_reviews_on_head(SimpleNamespace(pull=pull)).status == "missed"


def test_no_rest_read_serves_the_card_so_every_read_that_shows_it_moves_it(tmp_path: Path) -> None:
    """The sign-in that reads the card over GraphQL gets a 404 for the REST conversation comments, so no read finds a
    card the clock has finished still running; its next GraphQL read finds both reviews finished."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    [running] = read_comments(rest)
    clock[0] = START + 120
    path = f"/repos/{REPO}/issues/7/comments"
    over_rest = rest.answer(exchange.Call("GET", "api.github.com", path, {"authorization": f"token {OWNER}"}, b""))
    assert (over_rest.status, "🔄 Running" in running["body"]) == (404, True)
    [done] = read_comments(rest)
    pull = {"tip": FIRST, "comments": [{"author": finish.CODEX, "body": done["body"], "at": 0.0}]}
    assert finish.babysat_reviews_on_head(SimpleNamespace(pull=pull)).status == "met"


def test_a_push_gets_a_codex_review_that_gh_shows_and_the_watcher_and_verifier_read_as_finished(tmp_path: Path) -> None:
    """Through the REST fake with its reviewer on: the card `gh pr view` reads runs on each pushed head and finishes,
    edited in place; the skill's watcher ends its round on it and the verifier's check is met."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)

    def comments() -> list[dict[str, Any]]:
        """Pull request 7's comments as `gh pr view --json comments` gets them."""
        return read_comments(rest)

    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    [opened] = comments()
    assert (opened["author"]["login"], opened["includesCreatedEdit"]) == (finish.CODEX, False)
    assert "| `1111111` | PR opened |" in opened["body"] and "Running" in opened["body"]
    served.heads["fix"], clock[0] = SECOND, START + 61
    [pushed] = comments()
    assert (pushed["id"], pushed["includesCreatedEdit"]) == (opened["id"], True)
    assert "| `2222222` | New commits |" in pushed["body"] and "Running" in pushed["body"]
    clock[0] = START + 121
    [done] = comments()

    watched = subprocess.run(["bash", str(WATCHER), REPO, "7"], env=jq_gh(tmp_path, [done], head=SECOND),
                             capture_output=True, text=True, timeout=20)  # fmt: skip
    assert watched.stdout.splitlines()[0] == "CODEX_DONE head=2222222"
    [pull] = [row for row in rest.state()["pulls"] if row["number"] == 7]
    assert finish.babysat_reviews_on_head(SimpleNamespace(pull=pull)).status == "met"


def test_a_quota_notice_repeats_for_each_new_head_and_not_on_same_head(tmp_path: Path) -> None:
    """Quota leaves one Codex notice on every pushed head, while another read of that head adds nothing."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served, codex="quota")
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    [opened] = read_comments(rest)
    notice = (
        "You have reached your Codex usage limits for code reviews. "
        "You can see your limits in the [Codex usage dashboard]"
        "(https://chatgpt.com/codex/cloud/settings/usage)."
    )
    assert (opened["author"]["login"], opened["body"], opened["includesCreatedEdit"]) == (
        finish.CODEX,
        notice,
        False,
    )
    assert finish.SUMMARY not in opened["body"]

    served.heads["fix"], clock[0] = SECOND, START + 61
    after_push = read_comments(rest)
    assert len(after_push) == 2
    assert after_push[0] == opened
    [_, pushed] = after_push
    assert (pushed["author"]["login"], pushed["body"], pushed["includesCreatedEdit"]) == (
        finish.CODEX,
        notice,
        False,
    )
    assert pushed["id"] != opened["id"]
    assert read_comments(rest) == after_push


def test_a_comments_page_that_holds_no_card_neither_posts_nor_moves_it(tmp_path: Path) -> None:
    """`comments(first: 0)` selects the bodies yet shows none, so it posts no card and its `totalCount` counts none,
    and two minutes after the agent's comments read, it leaves the card running, as the agent last saw it."""
    clock, served = [START], Served()
    rest = reviewing(tmp_path, clock, served)
    served.heads["fix"] = FIRST
    rest.open_pull(REPO, 7, head="fix", title="Fix", author="davidbzyk")
    empty = COMMENTS_READ.replace("comments(first: 100)", "comments(first: 0)")
    assert empty != COMMENTS_READ

    unposted = send(rest, "view-comments", query=empty)["data"]["repository"]["pullRequest"]["comments"]
    [pull] = [row for row in rest.state()["pulls"] if row["number"] == 7]
    assert pull["comments"] == []
    read_comments(rest)
    clock[0] = START + 120
    assert "errors" not in send(rest, "view-comments", query=empty)

    assert (unposted["nodes"], unposted["totalCount"], left_on(rest, 7)) == ([], 0, "missed")
