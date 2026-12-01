"""Opening a pull request from a prompt workspace (2026-10-11): a user token that lives
for one request, answered in the shapes GitHub returned to the probe that day."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from custom_benchmarks_api_support import BODY as BENCHMARK
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    PLUGIN_FILES,
    PROMPTS_MANIFEST,
    _linked,
    _listing,
    _picks,
    _put,
    committed,
)
from test_repo_imports_api import COMMIT, REPO, FakeRepo
from test_repo_imports_api import repo as repo_fixture  # noqa: F401 -- a fixture
from test_repo_sources_api import OWNER, STRANGER, recorded

from ge_api.testing import as_user

PROBE = (
    Path(__file__).parents[3] / "packages/ge-core/tests/fixtures/github-app-2026-10-11"
)
ALPHA = "evals/tasks/alpha/instruction.md"
GIT = f"{REPO}/git"


def probed(name: str) -> dict:
    """One body GitHub answered the 2026-10-11 pull-request probe with."""
    return json.loads((PROBE / f"{name}.json").read_text())


def _sha(data: bytes) -> str:
    """A 40-hex id derived from what was sent, so each write answers its own sha."""
    return hashlib.sha1(data).hexdigest()


class FakeWrites:
    """GitHub's branch, commit and pull routes, kept as state and answered in the
    probe's body shapes; every other request goes to the recorded routes."""

    def __init__(self) -> None:
        """A repository whose `main` is the imported commit and holds no pulls."""
        self.requests: list[httpx.Request] = []
        self.refs = {"main": COMMIT}
        self.parents: dict[str, str] = {}
        self.pulls: dict[int, str] = {}
        self.refuse: str | None = None
        self.revoke_status = 204
        self.pull_status = 201
        self.github_user = recorded("user")

    def install(self, api_app) -> None:
        """Answer the app's GitHub calls here first."""
        transport = api_app.state.github_app._client._transport
        fallback = transport.handler
        transport.handler = lambda request: self.answer(request) or fallback(request)

    def sent(self, method: str, suffix: str) -> list[httpx.Request]:
        """The requests made with *method* to a path ending in *suffix*."""
        return [
            r
            for r in self.requests
            if r.method == method and r.url.path.endswith(suffix)
        ]

    def answer(self, request: httpx.Request) -> httpx.Response | None:
        """The stateful answer for a write route, None for anything else."""
        self.requests.append(request)
        path, method = request.url.path, request.method
        if method == "GET" and path == "/user":
            return httpx.Response(200, json=self.github_user)
        if method == "DELETE" and path.endswith("/token"):
            return httpx.Response(self.revoke_status, json={})
        if method == "DELETE" and path.startswith(f"{GIT}/refs/heads/"):
            self.refs.pop(path.removeprefix(f"{GIT}/refs/heads/"), None)
            return httpx.Response(204)
        if self.refuse and path.endswith(self.refuse) and method == "POST":
            return httpx.Response(403, json={"message": "Resource not accessible"})
        if method == "GET" and path.startswith(f"{GIT}/ref/heads/"):
            branch = path.removeprefix(f"{GIT}/ref/heads/")
            if branch not in self.refs:
                return httpx.Response(404, json=probed("git_ref_not_found"))
            body = probed("git_ref")
            body["object"]["sha"] = self.refs[branch]
            return httpx.Response(200, json=body)
        if method == "GET" and path.startswith(f"{GIT}/commits/"):
            sha = path.rpartition("/")[2]
            body = probed("git_commit")
            body["sha"], body["tree"]["sha"] = sha, f"tree-{sha}"[:40]
            return httpx.Response(200, json=body)
        if method == "POST" and path == f"{GIT}/blobs":
            sent = json.loads(request.content)
            body = probed("git_blob_created")
            body["sha"] = _sha(base64.b64decode(sent["content"]))
            return httpx.Response(201, json=body)
        if method == "POST" and path in (f"{GIT}/trees", f"{GIT}/commits"):
            body = probed(
                "git_tree_created" if path.endswith("trees") else "git_commit_created"
            )
            body["sha"] = _sha(request.content)
            if path.endswith("commits"):
                self.parents[body["sha"]] = json.loads(request.content)["parents"][0]
            return httpx.Response(201, json=body)
        if method == "POST" and path == f"{GIT}/refs":
            sent = json.loads(request.content)
            branch = sent["ref"].removeprefix("refs/heads/")
            if branch in self.refs:
                return httpx.Response(422, json=probed("git_ref_exists"))
            self.refs[branch] = sent["sha"]
            return httpx.Response(201, json=probed("git_ref_created"))
        if method == "PATCH" and path.startswith(f"{GIT}/refs/heads/"):
            branch = path.removeprefix(f"{GIT}/refs/heads/")
            sha = json.loads(request.content)["sha"]
            if self.parents.get(sha) != self.refs.get(branch):
                return httpx.Response(422, json=probed("git_ref_not_fast_forward"))
            self.refs[branch] = sha
            return httpx.Response(200, json=probed("git_ref_updated"))
        if method == "POST" and path == f"{REPO}/pulls":
            if self.pull_status != 201:
                return httpx.Response(
                    self.pull_status, json={"message": "Server Error"}
                )
            number = len(self.pulls) + 7
            self.pulls[number] = "open"
            return httpx.Response(201, json=self._pull(number))
        if method == "GET" and path.startswith(f"{REPO}/pulls/"):
            return httpx.Response(200, json=self._pull(int(path.rpartition("/")[2])))
        return None

    def _pull(self, number: int) -> dict:
        """Pull *number* in the probe's shape, open or closed as it stands."""
        body = probed("pull_created" if self.pulls[number] == "open" else "pull_closed")
        body["number"] = number
        body["html_url"] = (
            f"https://github.com{REPO.removeprefix('/repos')}/pull/{number}"
        )
        return body


@pytest.fixture
def repo(repo_fixture):  # noqa: F811 -- the imported fixture, by name
    """The stand-in repository `test_repo_imports_api` builds, installed on the app."""
    return repo_fixture


@pytest.fixture
def writes(api_app, repo) -> FakeWrites:
    """The stateful write routes, installed once the repository is."""
    return FakeWrites()


async def _ready(client, api_app, repo, writes: FakeWrites) -> str:
    """A linked benchmark with one skill edit and one instruction edit; its id."""
    benchmark_id, _ = await _linked(client, repo)
    writes.install(api_app)
    assert (
        await _put(client, benchmark_id, ORCHESTRATOR, b"# Tighter\n")
    ).status_code == 200
    assert (
        await _put(client, benchmark_id, ALPHA, b"Review the diff.\n")
    ).status_code == 200
    return benchmark_id


async def _start(client, benchmark_id: str, user: str = OWNER) -> httpx.Response:
    """Ask where to send *user* to sign in for the pull request."""
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/pull-request/start",
        headers=as_user(user),
    )


async def test_the_pull_request_sign_in_returns_to_the_callers_own_callback(
    client, session, users, api_app, repo, writes
) -> None:
    """Like Connect GitHub, the pull request's sign-in names the page's callback."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    back = "https://ge.example.com/github/callback"
    started = await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/pull-request/start",
        params={"callback": back},
        headers=as_user(OWNER),
    )
    assert started.status_code == 200, started.text
    query = parse_qs(urlparse(started.json()["authorize_url"]).query)
    assert query["redirect_uri"] == [back]


async def _push(client, benchmark_id: str, state: str | None = None) -> httpx.Response:
    """Complete the sign-in with GitHub's code, as the owner."""
    if state is None:
        url = (await _start(client, benchmark_id)).json()["authorize_url"]
        state = parse_qs(urlparse(url).query)["state"][0]
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/pull-request",
        json={"code": "code", "state": state},
        headers=as_user(OWNER),
    )


async def test_the_sign_in_names_the_benchmark_and_strangers_get_none(
    client, session, users, api_app, repo, writes
) -> None:
    """The authorize URL's state names the benchmark; another user's start is 404."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    started = await _start(client, benchmark_id)
    assert started.status_code == 200, started.text
    url = urlparse(started.json()["authorize_url"])
    assert url.netloc == "github.com"
    assert parse_qs(url.query)["state"][0].startswith(f"pr.{benchmark_id}.")
    assert (await _start(client, benchmark_id, STRANGER)).status_code == 404


async def test_a_push_commits_exactly_the_edits_and_opens_one_pull(
    client, session, users, api_app, repo, writes
) -> None:
    """One branch off main, one commit holding the edited skill file and the edited
    instruction at their repository paths, one pull; the token is revoked."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    pushed = await _push(client, benchmark_id)
    assert pushed.status_code == 200, pushed.text
    body = pushed.json()

    blobs = {
        base64.b64decode(json.loads(r.content)["content"])
        for r in writes.sent("POST", "/git/blobs")
    }
    assert blobs == {b"# Tighter\n", b"Review the diff.\n"}
    [tree] = writes.sent("POST", "/git/trees")
    sent_tree = json.loads(tree.content)
    assert sent_tree["base_tree"] == f"tree-{COMMIT}"[:40]
    assert sorted(entry["path"] for entry in sent_tree["tree"]) == [ALPHA, ORCHESTRATOR]
    [commit] = writes.sent("POST", "/git/commits")
    assert json.loads(commit.content)["parents"] == [COMMIT]
    [pull] = writes.sent("POST", "/pulls")
    assert json.loads(pull.content)["base"] == "main"
    assert writes.refs[body["branch"]] == body["commit"]
    assert sorted(body["files"]) == [ALPHA, ORCHESTRATOR]
    assert body["number"] == 7
    assert len(writes.sent("DELETE", "/token")) == 1

    listed = (await _listing(client, benchmark_id)).json()
    assert listed["pull_request"] == {
        "number": 7,
        "url": body["url"],
        "branch": body["branch"],
    }


async def test_the_pull_body_names_the_product_and_each_edited_path(
    client, session, users, api_app, repo, writes
) -> None:
    """The pull's body starts with "Edited on Standard Environments:", then lists
    each edited path."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    assert (await _push(client, benchmark_id)).status_code == 200
    [pull] = writes.sent("POST", "/pulls")
    lines = json.loads(pull.content)["body"].splitlines()
    assert lines[:2] == ["Edited on Standard Environments:", ""]
    assert sorted(lines[2:]) == [f"- `{ALPHA}`", f"- `{ORCHESTRATOR}`"]


async def test_a_second_push_adds_a_commit_to_the_open_pull(
    client, session, users, api_app, repo, writes
) -> None:
    """With the pull still open the branch fast-forwards; no second pull opens."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    first = (await _push(client, benchmark_id)).json()
    assert (
        await _put(client, benchmark_id, ORCHESTRATOR, b"# Tighter still\n")
    ).status_code == 200

    second = await _push(client, benchmark_id)
    assert second.status_code == 200, second.text
    assert second.json()["number"] == first["number"]
    assert writes.parents[second.json()["commit"]] == first["commit"]
    assert len(writes.sent("POST", "/pulls")) == 1
    assert len(writes.sent("PATCH", f"/refs/heads/{first['branch']}")) == 1


async def test_a_closed_pull_gets_a_new_branch_and_pull(
    client, session, users, api_app, repo, writes
) -> None:
    """After the owner closes the pull, the next push starts again from main."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    first = (await _push(client, benchmark_id)).json()
    writes.pulls[first["number"]] = "closed"
    assert (
        await _put(client, benchmark_id, ORCHESTRATOR, b"# Again\n")
    ).status_code == 200

    second = (await _push(client, benchmark_id)).json()
    assert second["number"] != first["number"]
    assert second["branch"] != first["branch"]
    assert writes.parents[second["commit"]] == COMMIT


async def test_an_edit_changed_on_main_refuses_naming_it_and_writes_nothing(
    client, session, users, api_app, repo, writes
) -> None:
    """When main's copy of an edited file differs from the imported one, the push
    names the path and makes no blob, and the token is still revoked."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    head = "f" * 40
    writes.refs["main"] = head
    imported = api_app.state.github_app._client._transport.handler
    moved = httpx.Response(
        200,
        json={
            "sha": head,
            "tree": [
                {
                    "path": ORCHESTRATOR,
                    "mode": "100644",
                    "type": "blob",
                    "sha": "a" * 40,
                }
            ],
            "truncated": False,
        },
    )
    api_app.state.github_app._client._transport.handler = lambda request: (
        moved if request.url.path == f"{GIT}/trees/{head}" else imported(request)
    )

    refused = await _push(client, benchmark_id)
    assert refused.status_code == 409, refused.text
    assert ORCHESTRATOR in refused.json()["detail"]
    assert ALPHA in refused.json()["detail"]
    assert writes.sent("POST", "/git/blobs") == []
    assert len(writes.sent("DELETE", "/token")) == 1


async def test_a_refused_write_reports_it_and_leaves_no_branch(
    client, session, users, api_app, repo, writes
) -> None:
    """A 403 on the first write answers the write-access message; no ref is made."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    writes.refuse = "/git/blobs"
    refused = await _push(client, benchmark_id)
    assert refused.status_code == 409, refused.text
    assert "cannot write to" in refused.json()["detail"]
    assert writes.sent("POST", "/git/refs") == []
    assert len(writes.sent("DELETE", "/token")) == 1


async def test_another_github_account_or_benchmark_is_refused(
    client, session, users, api_app, repo, writes
) -> None:
    """A state started for another benchmark is 403 before any exchange; signing in as
    a GitHub account other than the one that connected the repository is 409."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    other = await client.post(
        "/custom-benchmarks",
        json={**BENCHMARK, "name": "Other"},
        headers=as_user(OWNER),
    )
    assert other.status_code == 201, other.text
    url = (await _start(client, benchmark_id)).json()["authorize_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    crossed = await _push(client, other.json()["benchmark_id"], state)
    assert crossed.status_code == 403, crossed.text
    assert writes.sent("POST", "/login/oauth/access_token") == []

    writes.github_user = {**recorded("user"), "id": 1}
    refused = await _push(client, benchmark_id)
    assert refused.status_code == 409, refused.text
    assert "connected" in refused.json()["detail"]
    assert writes.sent("POST", "/git/blobs") == []


async def test_nothing_edited_is_refused_before_signing_in(
    client, session, users, api_app, repo, writes
) -> None:
    """With no edit there is nothing to commit, and GitHub's code is not exchanged."""
    benchmark_id, _ = await _linked(client, repo)
    writes.install(api_app)
    refused = await _push(client, benchmark_id)
    assert refused.status_code == 409, refused.text
    assert writes.sent("GET", "/user") == []


async def _merge_onto_main(
    api_app, writes: FakeWrites, landed: dict[str, bytes]
) -> None:
    """Close the pull as merged and move main to a commit whose tree holds *landed*
    (path to content) over the imported tree."""
    client = api_app.state.github_app._client
    imported = (await client.get(f"https://api.github.com{GIT}/trees/{COMMIT}")).json()
    head = "e" * 40
    tree = [
        {**entry, "sha": FakeRepo._blob_sha(landed[entry["path"]])}
        if entry["path"] in landed
        else entry
        for entry in imported["tree"]
    ]
    for number in writes.pulls:
        writes.pulls[number] = "closed"
    writes.refs["main"] = head
    handler = client._transport.handler
    moved = httpx.Response(200, json={"sha": head, "tree": tree, "truncated": False})
    client._transport.handler = lambda request: (
        moved if request.url.path == f"{GIT}/trees/{head}" else handler(request)
    )


async def test_an_edit_main_already_holds_counts_as_landed_not_changed(
    client, session, users, api_app, repo, writes
) -> None:
    """After the pull merges, main's copy equals the edit: the next push neither
    refuses it nor sends it again, and carries only the edits still to land."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    assert (await _push(client, benchmark_id)).status_code == 200
    await _merge_onto_main(api_app, writes, {ORCHESTRATOR: b"# Tighter\n"})
    assert (
        await _put(client, benchmark_id, ALPHA, b"Review it twice.\n")
    ).status_code == 200
    blobs_before = len(writes.sent("POST", "/git/blobs"))

    pushed = await _push(client, benchmark_id)
    assert pushed.status_code == 200, pushed.text
    assert pushed.json()["files"] == [ALPHA]
    sent = writes.sent("POST", "/git/blobs")[blobs_before:]
    assert [base64.b64decode(json.loads(r.content)["content"]) for r in sent] == [
        b"Review it twice.\n"
    ]
    assert writes.parents[pushed.json()["commit"]] == "e" * 40


async def test_every_edit_already_on_main_is_refused_with_nothing_to_push(
    client, session, users, api_app, repo, writes
) -> None:
    """When main holds every edit, there is nothing to commit and no blob is made."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    assert (await _push(client, benchmark_id)).status_code == 200
    await _merge_onto_main(
        api_app, writes, {ORCHESTRATOR: b"# Tighter\n", ALPHA: b"Review the diff.\n"}
    )
    blobs_before = len(writes.sent("POST", "/git/blobs"))

    refused = await _push(client, benchmark_id)
    assert refused.status_code == 409, refused.text
    assert "already on main" in refused.json()["detail"]
    assert len(writes.sent("POST", "/git/blobs")) == blobs_before


async def test_a_failed_revoke_after_the_push_keeps_the_pull_on_record(
    client, session, users, api_app, repo, writes
) -> None:
    """GitHub refusing the revoke must not lose the pull just opened: the token expires
    on its own, and losing the record would open a duplicate pull next time."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    writes.revoke_status = 500
    pushed = await _push(client, benchmark_id)
    assert pushed.status_code == 200, pushed.text
    listed = (await _listing(client, benchmark_id)).json()
    assert listed["pull_request"]["number"] == pushed.json()["number"]


async def test_an_executable_file_keeps_its_mode(
    client, session, users, api_app, repo, writes
) -> None:
    """An edited 100755 file is committed as 100755, not as a plain file."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    handler = api_app.state.github_app._client._transport.handler
    tree_path = f"{GIT}/trees/{COMMIT}"

    def executable(request):
        """The imported tree with the orchestrator's SKILL.md marked executable."""
        response = handler(request)
        if request.url.path != tree_path:
            return response
        body = json.loads(response.content)
        for entry in body["tree"]:
            if entry["path"] == ORCHESTRATOR:
                entry["mode"] = "100755"
        return httpx.Response(200, json=body)

    api_app.state.github_app._client._transport.handler = executable
    assert (await _push(client, benchmark_id)).status_code == 200
    [tree] = writes.sent("POST", "/git/trees")
    modes = {e["path"]: e["mode"] for e in json.loads(tree.content)["tree"]}
    assert modes == {ORCHESTRATOR: "100755", ALPHA: "100644"}


async def test_a_mode_changed_on_main_is_kept_not_reverted(
    client, session, users, api_app, repo, writes
) -> None:
    """A file made executable on main since the import keeps that mode in the pull,
    since the blob is unchanged and only the edit's content is ours."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    head = "e" * 40
    writes.refs["main"] = head
    handler = api_app.state.github_app._client._transport.handler

    def chmodded(request):
        """Main's tree is the imported one with SKILL.md now executable."""
        if request.url.path != f"{GIT}/trees/{head}":
            return handler(request)
        imported = httpx.Request("GET", str(request.url).replace(head, COMMIT))
        body = json.loads(handler(imported).content)
        body["sha"] = head
        for entry in body["tree"]:
            if entry["path"] == ORCHESTRATOR:
                entry["mode"] = "100755"
        return httpx.Response(200, json=body)

    api_app.state.github_app._client._transport.handler = chmodded
    pushed = await _push(client, benchmark_id)
    assert pushed.status_code == 200, pushed.text
    [tree] = writes.sent("POST", "/git/trees")
    modes = {e["path"]: e["mode"] for e in json.loads(tree.content)["tree"]}
    assert modes[ORCHESTRATOR] == "100755"


@pytest.mark.parametrize("picked", [False, True])
async def test_a_skill_edit_is_also_written_to_every_mirror_holding_that_skill(
    client, session, users, api_app, repo, writes, picked
) -> None:
    """`[prompts].mirrors` names folders baked with each skill; the pull writes the
    edit there too, only where that skill is baked, and picks keep the mirrors."""
    mirrored = PROMPTS_MANIFEST + b'mirrors = ["evals/tasks/*/environment/skills"]\n'
    benchmark_id, _ = await _linked(client, repo, manifest=mirrored)
    alpha = "evals/tasks/alpha/environment/skills/review-orchestrator/SKILL.md"
    beta = "evals/tasks/beta/environment/skills/review-security/SKILL.md"
    # A folder named like the skill but holding no SKILL.md is not a baked copy.
    gamma = "evals/tasks/gamma/environment/skills/review-orchestrator/notes.md"
    copies = {alpha: PLUGIN_FILES[ORCHESTRATOR], beta: b"# Security\n", gamma: b"x\n"}
    repo.install(committed(repo, PLUGIN_FILES | copies, mirrored))
    writes.install(api_app)
    if picked:
        body = {"skills": ["src/plugin/skills/review-orchestrator"], "files": []}
        assert (await _picks(client, benchmark_id, body)).status_code == 200
    assert (
        await _put(client, benchmark_id, ORCHESTRATOR, b"# Tighter\n")
    ).status_code == 200

    pushed = await _push(client, benchmark_id)

    assert pushed.status_code == 200, pushed.text
    assert pushed.json()["files"] == [ORCHESTRATOR, alpha]
    [tree] = writes.sent("POST", "/git/trees")
    shas = {e["path"]: e["sha"] for e in json.loads(tree.content)["tree"]}
    assert set(shas) == {ORCHESTRATOR, alpha}
    assert shas[alpha] == shas[ORCHESTRATOR]


async def test_a_re_push_keeps_others_commits_and_reverts_a_discarded_edit(
    client, session, users, api_app, repo, writes
) -> None:
    """An update builds on the branch tip, keeping others' commits; a path the last push
    wrote and the workspace no longer edits takes main's copy."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    first = (await _push(client, benchmark_id)).json()
    foreign = "d" * 40
    writes.parents[foreign] = first["commit"]
    writes.refs[first["branch"]] = foreign
    discarded = await client.delete(
        f"/custom-benchmarks/{benchmark_id}/prompts/files/{ORCHESTRATOR}",
        headers=as_user(OWNER),
    )
    assert discarded.status_code == 204, discarded.text

    second = await _push(client, benchmark_id)
    assert second.status_code == 200, second.text
    tree = json.loads(writes.sent("POST", "/git/trees")[-1].content)
    assert tree["base_tree"] == f"tree-{foreign}"[:40]
    imported = (
        await api_app.state.github_app._client.get(
            f"https://api.github.com{GIT}/trees/{COMMIT}"
        )
    ).json()
    base_sha = next(e["sha"] for e in imported["tree"] if e["path"] == ORCHESTRATOR)
    entries = {e["path"]: e["sha"] for e in tree["tree"]}
    assert entries[ORCHESTRATOR] == base_sha
    assert writes.parents[second.json()["commit"]] == foreign


async def test_a_pull_that_fails_to_open_leaves_no_branch(
    client, session, users, api_app, repo, writes
) -> None:
    """When GitHub refuses the pull after the branch exists, the branch is deleted so a
    retry does not leave one behind per attempt."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    writes.pull_status = 500
    failed = await _push(client, benchmark_id)
    assert failed.status_code == 502, failed.text
    assert [b for b in writes.refs if b != "main"] == []


async def test_a_discarded_edit_goes_back_to_mains_current_content(
    client, session, users, api_app, repo, writes
) -> None:
    """When main changed a file after the pull opened, discarding the edit restores
    main's copy on the branch, so the pull never proposes reverting main."""
    benchmark_id = await _ready(client, api_app, repo, writes)
    first = (await _push(client, benchmark_id)).json()
    gh = api_app.state.github_app._client
    imported = (await gh.get(f"https://api.github.com{GIT}/trees/{COMMIT}")).json()
    newer = "a" * 40
    head = "c" * 40
    tree = [
        {**entry, "sha": newer} if entry["path"] == ORCHESTRATOR else entry
        for entry in imported["tree"]
    ]
    writes.refs["main"] = head
    handler = gh._transport.handler
    moved = httpx.Response(200, json={"sha": head, "tree": tree, "truncated": False})
    gh._transport.handler = lambda request: (
        moved if request.url.path == f"{GIT}/trees/{head}" else handler(request)
    )
    discarded = await client.delete(
        f"/custom-benchmarks/{benchmark_id}/prompts/files/{ORCHESTRATOR}",
        headers=as_user(OWNER),
    )
    assert discarded.status_code == 204, discarded.text
    assert (
        await _put(client, benchmark_id, ALPHA, b"Review it again.\n")
    ).status_code == 200

    second = await _push(client, benchmark_id)
    assert second.status_code == 200, second.text
    assert second.json()["number"] == first["number"]
    sent = json.loads(writes.sent("POST", "/git/trees")[-1].content)
    assert {e["path"]: e["sha"] for e in sent["tree"]}[ORCHESTRATOR] == newer
