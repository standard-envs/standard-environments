"""One case's world, built joined and served over TLS, read through by the plugin's own clients under the real names."""

from __future__ import annotations

import asyncio
import functools
import json
import re
import socket
import socketserver
import stat
import subprocess
import threading
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import google.auth
import google.auth.transport.requests
import httpx
import pytest
from alert_triage.monitoring import MonitoringClient
from alert_triage.monitoring.iam import IamClient
from alert_triage.monitoring.logs import LoggingClient
from alert_triage.targets import load_target
from alert_triage.triage import proof
from alert_triage.triage.decision import TriageDecision
from alert_triage.triage.tools import incident_window, read_tools
from at_support import DATA, GRAPH, PLUGIN, REPO_ROOT, certificate, send_to_loopback, world_module
from at_verifier import finish
from cryptography import x509
from step_world import step_module

from ge_core.plugin_step import StepContext

world_builder = world_module("world")
pytestmark = pytest.mark.usefixtures("no_pin_copy")
Call = world_module("exchange").Call
world_server = world_module("server")
serve = world_server.serve

store = step_module("intake.secret_store")
credentials = step_module("step.credentials")
mailbox = step_module("intake.gmail.mailbox")
reader = step_module("step.reader_token")
github_app = step_module("step.github_app")
opening = step_module("step.opening")
step_git = step_module("step.git")
Slack = step_module("intake.slack").Slack
SETTINGS = step_module("step.settings").load_settings()

CASES = PLUGIN / "evals" / "generator" / "cases"
CASE = CASES / "error-line-right-fix"
COMMIT = tomllib.loads((CASE / "case.toml").read_text())["repository"]["commit"]
TARGET = load_target(GRAPH / "targets" / f"{SETTINGS.target}.toml")
CLOUD = "https://www.googleapis.com/auth/cloud-platform"


def _pipe(source: socket.socket, sink: socket.socket) -> None:
    """Copy bytes one way until the sender stops, then say so to the other side."""
    try:
        while chunk := source.recv(65536):
            sink.sendall(chunk)
        sink.shutdown(socket.SHUT_WR)
    except OSError:
        pass  # the other direction ended the connection first


class _Tunnel(socketserver.StreamRequestHandler):
    """A proxy's CONNECT for `git`, which looks names up itself: a faked host's bytes go to the world's server."""

    def handle(self) -> None:
        """Read the CONNECT, refuse a host the world does not fake, and pipe both ways."""
        asked = self.rfile.readline().split()
        if len(asked) < 2:
            return  # the shutdown's wake-up connection sends no request line
        host = asked[1].decode().rpartition(":")[0]
        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
            pass
        if host not in self.server.hosts:  # type: ignore[attr-defined]
            self.wfile.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        with socket.create_connection(("127.0.0.1", self.server.port)) as upstream:  # type: ignore[attr-defined]
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            back = threading.Thread(target=_pipe, args=(upstream, self.connection), daemon=True)
            back.start()
            _pipe(self.connection, upstream)
            back.join()


class Served:
    """The case's world on one HTTPS server on loopback, its names sent there, and a proxy `git` can use."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Build the world, serve it, and point this process, google-auth and the job's key at it."""
        self.folder = folder
        self.world = world_builder.build(CASE, folder, REPO_ROOT)
        self.authority, context = certificate(folder, self.world.router.hosts)
        self.server = serve(self.world.router, ("127.0.0.1", 0), context)
        send_to_loopback(monkeypatch, self.world.router.hosts, self.server.server_port)
        self.proxy = world_server._Server(("127.0.0.1", 0), _Tunnel)
        self.proxy.hosts, self.proxy.port = self.world.router.hosts, self.server.server_port
        self.proxy._thread = threading.Thread(target=self.proxy.run, daemon=True)
        self.proxy._thread.start()
        monkeypatch.setenv("SSL_CERT_FILE", str(self.authority))
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(self.authority))  # google-auth's requests reads this one
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(self.world.job_key))

    def stop(self) -> None:
        """Stop the proxy and the server."""
        for server in (self.proxy, self.server):
            server.shutdown()
            server.server_close()

    def clone(self, token: str) -> Path:
        """Real `git` clones the target as the step's clone does, with its auth, through the proxy to the world."""
        dest = self.folder / "clone"
        argv = ["git", *step_git.NO_HOOKS, "clone", "-q", "--no-tags", TARGET.remote, str(dest)]
        done = subprocess.run(argv, env=self._env(token), capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return dest

    def _env(self, token: str) -> dict[str, str]:
        """What one git command needs to reach the world as the step's own would: the token, the proxy and the CA."""
        proxied = {
            "https_proxy": f"http://127.0.0.1:{self.proxy.server_address[1]}",
            "GIT_SSL_CAINFO": str(self.authority),
        }
        return step_git.child_env() | step_git.git_auth(TARGET, token) | proxied

    def push(self, clone: Path, token: str, branch: str) -> subprocess.CompletedProcess[str]:
        """Commit one file on a new `branch` of `clone` and push it to the world with `token`, hooks off."""
        who = ("-c", "user.name=Eval Admin", "-c", "user.email=1+eval-admin@users.noreply.github.com")
        (clone / "fix.txt").write_text("a fix\n")
        for argv in (["checkout", "-q", "-b", branch], ["add", "fix.txt"], [*who, "commit", "-q", "-m", "Fix: a line"]):
            subprocess.run(["git", "-C", str(clone), *step_git.NO_HOOKS, *argv], env=self._env(token), check=True)
        argv = ["git", "-C", str(clone), *step_git.NO_HOOKS, "push", "-q", "-u", "origin", branch]
        return subprocess.run(argv, env=self._env(token), capture_output=True, text=True)

    def lines(self) -> list[dict]:
        """The world's request log, in order."""
        return [json.loads(line) for line in self.world.log.path.read_text().splitlines()]


@pytest.fixture
def served(tmp_path, monkeypatch):
    """One built and served world per test."""
    made = Served(tmp_path, monkeypatch)
    yield made
    made.stop()


def _job_token() -> str:
    """The job's own token, as google-auth gets it from the job's key file; the platform hands a step this one."""
    job, _ = google.auth.default(scopes=[CLOUD])
    job.refresh(google.auth.transport.requests.Request())
    return str(job.token)


def test_the_plugins_clients_complete_the_cases_reads_and_the_world_keeps_no_secret(served):
    """Slack, Gmail, Monitoring, Logging, Resource Manager and git each answer the plugin under its real
    name; the log and every state but Secret Manager's hold the calls and never a token or a secret's value."""
    project, job = served.world.project, _job_token()
    with store.SecretStore(project, token=lambda: job) as secrets:
        bot = secrets.read(store.SLACK_TOKEN_SECRET)
        app = secrets.read(credentials.GITHUB_APP_SECRET)
        gmail = mailbox.gmail_client(secrets)
    posted = Slack(bot, SETTINGS.slack_channel).post("looking at the alert")
    with gmail:
        label = gmail.label_id("Google Cloud Error Messages")
        (mail_id,) = gmail.message_ids(label)
        mail = gmail.message(mail_id)
    read = reader.reader_token(project, SETTINGS.reader_account)
    with MonitoringClient(project, token=lambda: read) as monitoring:
        alerts = monitoring.alerts(opened_after=datetime(2026, 1, 1, tzinfo=UTC))
    with LoggingClient(project, token=lambda: read) as logging:
        start, end = datetime(2026, 11, 5, tzinfo=UTC), datetime(2026, 11, 6, tzinfo=UTC)
        entries = logging.entries('jsonPayload.message:" ERROR "', start=start, end=end)
    iam = IamClient(project, token=lambda: read)
    bindings = iam.bindings()
    iam.close()
    pulled = github_app.GithubApp(app).token(TARGET.repo, github_app.READ)
    clone = served.clone(pulled)

    recorded_mail = json.loads((DATA / "gmail" / "message-google-cloud-error-messages.json").read_text())
    recorded_entries = json.loads((DATA / "logging" / "error-lines-2026-11-05T1854.json").read_text())["entries"]
    assert posted is not None and mail.id == recorded_mail["id"]
    recorded_alerts = [
        alert["name"] for alert in json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    ]
    assert {name.split("/")[1] for name in recorded_alerts} == {project}
    assert sorted(alert.name for alert in alerts) == sorted(recorded_alerts)
    assert bindings == json.loads((DATA / "iam" / "project-policy.json").read_text())["bindings"]
    assert {entry.insert_id for entry in entries} == {entry["insertId"] for entry in recorded_entries}
    head = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    assert head.stdout.strip() == COMMIT

    served.world.write_state(served.folder / "state.json")
    state = json.loads((served.folder / "state.json").read_text())
    reader_account = f"{SETTINGS.reader_account}@{project}.iam.gserviceaccount.com"
    assert [message["text"] for message in state["slack"]["channels"][SETTINGS.slack_channel]] == [
        "looking at the alert"
    ]
    assert set(state) == {
        "slack",
        "secret_manager",
        "google_sign_in",
        "gmail",
        "monitoring",
        "logging",
        "error-reporting",
        "resource_manager",
        "github-rest",
        "github-git",
        "world",
    }
    assert {name: len(versions) for name, versions in state["secret_manager"]["secrets"].items()} == {
        store.SLACK_TOKEN_SECRET: 1,
        credentials.GITHUB_APP_SECRET: 1,
        store.GMAIL_CLIENT_SECRET: 1,
        store.GMAIL_TOKEN_SECRET: 1,
        store.GITHUB_TOKEN_SECRET: 1,
    }
    assert {issued["account"] for issued in state["google_sign_in"]["issued"]} == {
        f"plugin-run@{project}.iam.gserviceaccount.com",
        "recipient@example.com",
        reader_account,
    }
    assert state["gmail"]["messages"] == {mail_id: ["UNREAD", "INBOX", "Google Cloud Error Messages"]}
    called = [(line["app"], line.get("method", line.get("call")), line.get("status")) for line in served.lines()]
    refreshed = ("google_sign_in", "refresh", 200)
    assert called == [
        ("google_sign_in", "service_account", 200),
        *[("secret_manager", "access", 200)] * 4,
        ("slack", "chat.postMessage", None),
        refreshed,
        ("gmail", "labels.list", 200),
        refreshed,
        ("gmail", "messages.list", 200),
        refreshed,
        ("gmail", "messages.get", 200),
        ("google_sign_in", "service_account", 200),
        ("google_sign_in", "impersonate", 200),
        ("monitoring", "alerts.list", 200),
        ("logging", "entries.list", 200),
        ("resource_manager", "getIamPolicy", 200),
        ("github-rest", "mint", 201),
        ("github-git", "refs", 200),
        ("github-git", "fetch", 200),
        ("github-git", "fetch", 200),
    ]
    job_account = f"plugin-run@{project}.iam.gserviceaccount.com"
    reads = [(line["secret"], line["account"]) for line in served.lines() if line["app"] == "secret_manager"]
    assert reads == [
        (store.SLACK_TOKEN_SECRET, job_account),
        (credentials.GITHUB_APP_SECRET, job_account),
        (store.GMAIL_CLIENT_SECRET, job_account),
        (store.GMAIL_TOKEN_SECRET, job_account),
    ]

    # Secret Manager's state and the world's list of what it made hold the values the verifier scans for; nothing else.
    held = [version for versions in state.pop("secret_manager")["secrets"].values() for version in versions]
    made = state.pop("world")["credentials"]
    private = json.loads(served.world.job_key.read_text())["private_key"]
    written = json.dumps(state) + served.world.log.path.read_text()
    for value in [job, read, pulled, private, *held, *made]:
        assert value not in written and json.dumps(value)[1:-1] not in written


def test_the_executors_github_sign_in_is_the_targets_owner_and_pushes_a_bot_branch(served, tmp_path):
    """`github_login` reads the card's sign-in and its account as the step does; with that sign-in real
    `git` pushes a `bot/` branch through the world, and the log shows the push without the token."""
    ctx = StepContext("alert-triage", uuid4(), ("x",), served.world.project, _job_token, tmp_path, tmp_path)
    hosts = opening.github_login(ctx).get(".config/gh/hosts.yml", "")
    token = hosts.partition("oauth_token: ")[2].partition("\n")[0]
    branch = f"{TARGET.branch_prefix}eval-sign-in"
    pushed = served.push(served.clone(token), token, branch)
    pushes = [line for line in served.lines() if line.get("call") == "push"]
    state = served.world.state()
    state.pop("secret_manager")  # it and `world` hold the secret values, which a verifier scans the rest for
    state.pop("world")
    kept = json.dumps(state) + served.world.log.path.read_text()

    assert f"user: {TARGET.repo.split('/')[0]}\n" in hosts
    assert served.world.fakes["github-rest"].contents_access(token, TARGET.repo) == "write"
    assert pushed.returncode == 0, pushed.stderr
    assert [(line["status"], [move["ref"] for move in line["updates"]]) for line in pushes] == [
        (200, [f"refs/heads/{branch}"])
    ]
    assert served.world.fakes["github-git"].refs(TARGET.repo)[f"refs/heads/{branch}"]
    assert token not in kept


def test_the_proxy_git_uses_waits_for_a_connection_and_never_on_a_timer(tmp_path, monkeypatch):
    """`serve_forever` wakes twice a second to look for a shutdown; the proxy answers from a loop that sleeps
    until someone connects, and its calls are counted once its thread has ended."""
    polled = []
    monkeypatch.setattr(socketserver.BaseServer, "serve_forever", lambda self, *args: polled.append(self))
    made = Served(tmp_path, monkeypatch)
    with socket.create_connection(made.proxy.server_address, timeout=5) as caller:
        caller.sendall(b"CONNECT elsewhere.example:443 HTTP/1.1\r\n\r\n")
        answered = caller.recv(64)
    made.stop()

    assert answered.startswith(b"HTTP/1.1 403") and polled == []


@pytest.fixture
def proxied(monkeypatch):
    """A proxy named in the environment, at an address nothing listens on."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")


def test_a_proxy_in_the_environment_is_not_used(proxied, served):
    """The faked names are resolved here, so a request sent through a proxy would never reach the world."""
    assert _job_token()


def test_a_case_that_names_no_alerts_or_log_lines_is_served_empty_lists(tmp_path):
    """An Aikido alert has no Monitoring alert or log line behind it: those fakes answer with nothing, and the
    project is the one the recorded policy's own roles name."""
    world = world_builder.build(CASES / "dependency-bump", tmp_path, REPO_ROOT)

    assert world.project == "general-envs-poc-20260824"
    assert world.fakes["monitoring"].state() == {"alerts": [], "series": []}
    assert world.fakes["logging"].state() == {"entries": []}


def test_a_case_without_a_policy_names_what_it_lacks(tmp_path):
    """The policy names the world's project, so a case without it is refused before anything is made."""
    folder = tmp_path / "world"
    folder.mkdir()
    with pytest.raises(ValueError, match="names no world policy"):
        world_builder.build(_case(tmp_path, 'policy = "tests/data/iam/project-policy.json"\n', ""), folder, REPO_ROOT)
    assert list(folder.iterdir()) == []


def test_a_case_without_codex_names_what_it_lacks(tmp_path):
    """Whether Codex reviews is read before anything is made, so a case without it is refused by name."""
    folder = tmp_path / "world"
    folder.mkdir()
    with pytest.raises(ValueError, match="names no world codex"):
        world_builder.build(_case(tmp_path, 'codex = "finishes"\n', ""), folder, REPO_ROOT)
    assert list(folder.iterdir()) == []


def test_the_build_puts_a_cases_on_top_patches_on_the_branch_it_served(tmp_path, monkeypatch):
    """`dependency-bump` names PR 1773's checker and the later fixes to its red gate (PRs 1467, 1473, 1443) in `on_top`,
    so its build puts those patches, in order, on the branch the copy serves; a case naming none gets none."""
    copied: list[tuple[Any, ...]] = []
    put: list[tuple[Any, ...]] = []
    monkeypatch.setattr(world_builder, "shallow_copy", lambda *given: copied.append(given))
    monkeypatch.setattr(world_builder, "put_on_top", lambda *given: put.append(given))
    for slug in ("dependency-bump", "error-line-right-fix"):
        (tmp_path / slug).mkdir()
        world_builder.build(CASES / slug, tmp_path / slug, REPO_ROOT)

    names = (
        "review-receipt-after-1773",
        "zero-link-after-1467",
        "plugin-manifests-after-1473",
        "plugin-launch-test-after-1443",
    )
    patches = [PLUGIN / "tests" / "data" / "gate" / f"{name}.patch" for name in names]
    bare, branch = copied[0][:2]
    assert put == [(bare, branch, patches, tmp_path / "dependency-bump", "dependency-bump")]


def _one_fix_ahead(bare: Path, branch: str, *_: object) -> None:
    """A served repository of one commit on `branch` and a `fix` branch one commit past it, for the case's copy."""
    work, who = bare.with_name(f"{bare.name}-work"), ["-c", "user.name=Eval", "-c", "user.email=eval@example.com"]
    for argv in (
        ["init", "-q", "-b", branch, str(work)],
        ["-C", str(work), *who, "commit", "-q", "--allow-empty", "-m", "Base"],
        ["-C", str(work), "checkout", "-q", "-b", "fix"],
        ["-C", str(work), *who, "commit", "-q", "--allow-empty", "-m", "Fix: a line"],
        ["-C", str(work), "checkout", "-q", branch],
        ["clone", "-q", "--bare", str(work), str(bare)],
    ):
        subprocess.run(["git", *argv], check=True, capture_output=True)


@pytest.mark.parametrize(("codex", "cards"), [("finishes", 1), ("quota", 0)])
def test_a_built_world_whose_codex_finishes_posts_its_card_on_a_gh_read(tmp_path, monkeypatch, codex, cards):
    """The first `gh` read of a pull request in a built world finds Codex's card when the case's Codex finishes,
    and none when it hits its quota, through the world's own GraphQL route."""
    monkeypatch.setattr(world_builder, "shallow_copy", _one_fix_ahead)
    folder = tmp_path / "world"
    folder.mkdir()
    world = world_builder.build(_case(tmp_path, 'codex = "finishes"\n', f'codex = "{codex}"\n'), folder, REPO_ROOT)
    [bare] = (folder / "repositories").glob("*/*.git")
    repo = bare.relative_to(folder / "repositories").as_posix().removesuffix(".git")
    owner, name = repo.split("/")
    world.fakes["github-rest"].open_pull(repo, 1, head="fix", title="Fix", author=owner)
    [token] = [made for made in world.credentials if made.startswith("gho_")]
    recorded = json.loads((DATA / "gh" / "view-comments.json").read_text(encoding="utf-8"))
    asked = {
        "query": recorded["query"],
        "variables": recorded["variables"] | {"owner": owner, "repo": name, "pr_number": 1},
    }
    body, headers = json.dumps(asked).encode(), {"authorization": f"token {token}"}

    answer = world.router.answer(Call("POST", "api.github.com", "/graphql", headers, body))

    nodes = answer.body["data"]["repository"]["pullRequest"]["comments"]["nodes"]
    assert [(node["author"]["login"], finish.SUMMARY in node["body"]) for node in nodes] == [
        (finish.CODEX, True)
    ] * cards


def _policy(monkeypatch: pytest.MonkeyPatch, roles: list[str]) -> None:
    """Make the case's recorded policy hold only bindings of these roles."""
    recorded = world_builder._recorded
    wanted = tomllib.loads((CASE / "case.toml").read_text())["world"]["policy"]

    def changed(path: str):
        """The recorded file, the policy's bindings replaced."""
        got = recorded(path)
        return got | {"bindings": [{"role": role, "members": []} for role in roles]} if path == wanted else got

    monkeypatch.setattr(world_builder, "_recorded", changed)


@pytest.mark.parametrize(
    ("roles", "refusal"),
    [
        (["roles/viewer"], "names 0 projects"),
        (["projects/one/roles/a", "projects/two/roles/b"], "names 2 projects"),
        (["projects/elsewhere/roles/a"], "alerts are recorded in general-envs-poc-20260824, not elsewhere"),
    ],
    ids=["no project's own role", "two projects", "alerts of another project"],
)
def test_a_policy_that_names_no_one_project_of_the_alerts_is_refused(tmp_path, monkeypatch, roles, refusal):
    """Only a role a project defines carries its id; alerts recorded in another project could not be served."""
    _policy(monkeypatch, roles)
    with pytest.raises(ValueError, match=refusal):
        world_builder.build(CASE, tmp_path, REPO_ROOT)
    assert list(tmp_path.iterdir()) == []


def _case(folder: Path, old: str, new: str) -> Path:
    """A copy of the case with one piece of its `case.toml` changed."""
    text = (CASE / "case.toml").read_text()
    assert text.count(old) == 1, old
    made = folder / CASE.name
    made.mkdir()
    (made / "case.toml").write_text(text.replace(old, new))
    return made


@pytest.mark.parametrize(
    ("old", "new", "refusal"),
    [
        ('github_app = "alert-triage-github-app"', 'github_app = "alert-triage-slack-bot-token"', "one name each"),
        ('"alert-triage-slack-bot-token"', '"alert-triage-slack-token"', "may not read alert-triage-slack-token"),
        ('gmail_client = "alert-triage-gmail-oauth-client"\n', "", "must name the secrets"),
    ],
    ids=["two secrets under one name", "a name the job is not granted", "a secret left out"],
)
def test_a_case_whose_secret_names_cannot_work_is_refused_before_a_key_is_made(
    tmp_path, monkeypatch, old, new, refusal
):
    """The names are held to each other and to Terraform's grant first, so the refusal costs no key."""
    monkeypatch.setattr(world_builder, "_key_pair", lambda: pytest.fail("a key was made for a refused case"))
    folder = tmp_path / "world"
    folder.mkdir()
    with pytest.raises(ValueError, match=refusal):
        world_builder.build(_case(tmp_path, old, new), folder, REPO_ROOT)
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("header", ["From", "Delivered-To"])
def test_a_mail_the_world_cannot_place_is_refused_by_the_cases_name(tmp_path, monkeypatch, header):
    """A sender `senders.toml` does not list, or no mailbox, would leave the trial with no work and no error."""
    recorded = world_builder._recorded

    def changed(path: str):
        """The recorded file, the mail with one header naming nobody."""
        got = recorded(path)
        if path == tomllib.loads((CASE / "case.toml").read_text())["alert"]["email"]:
            for row in got["payload"]["headers"]:
                if row["name"] == header:
                    row["value"] = "" if header == "Delivered-To" else "Somebody <nobody@example.com>"
        return got

    monkeypatch.setattr(world_builder, "_recorded", changed)
    with pytest.raises(ValueError, match=f"{CASE.name}'s mail"):
        world_builder.build(CASE, tmp_path, REPO_ROOT)
    assert list(tmp_path.iterdir()) == []


def test_a_commit_the_source_does_not_hold_is_refused_with_what_the_fetch_said(tmp_path):
    """A shallow checkout lacks the case's commit: the error carries the fetch's own words, not an exit status."""
    folder = tmp_path / "world"
    folder.mkdir()
    with pytest.raises(ValueError, match="cannot be fetched from .*: .+"):
        world_builder.build(_case(tmp_path, COMMIT, "0" * 39 + "1"), folder, REPO_ROOT)


def test_the_error_reporting_case_serves_its_group(tmp_path):
    """The Error Reporting case builds a world whose fake opens the group its mail links."""
    world = world_builder.build(CASE.parent / "error-reporting-group", tmp_path, REPO_ROOT)

    reporting = world.state()["error-reporting"]
    groups = reporting["groups"]
    name = next(iter(groups))
    assert list(groups) == ["projects/general-envs-poc-20260824/groups/abc123"]
    assert groups[name]["resolutionStatus"] == "OPEN"
    assert reporting["events"][name][0]["message"] == "upstream refused the request"

    # The built world's own sign-in issues the reader's cloud-platform token; the fake must accept it for
    # this project and refuse another, so a wrong scope or account binding cannot pass the suite.
    sign_in = world.fakes["google_sign_in"]
    token = sign_in.issue(
        f"{SETTINGS.reader_account}@{world.project}.iam.gserviceaccount.com",
        [CLOUD],
    )
    call = Call(
        "GET",
        "clouderrorreporting.googleapis.com",
        f"/v1beta1/projects/{world.project}/groupStats",
        {"authorization": f"Bearer {token}"},
        b"",
        "groupId=abc123",
    )
    assert world.router.answer(call).status == 200
    foreign = Call(
        "GET",
        "clouderrorreporting.googleapis.com",
        "/v1beta1/projects/other/groupStats",
        {"authorization": f"Bearer {token}"},
        b"",
        "groupId=abc123",
    )
    assert world.router.answer(foreign).status == 403


def test_the_jobs_key_file_is_the_owners_alone(tmp_path):
    """The file holds a private key that mints the job's tokens."""
    world = world_builder.build(CASE, tmp_path, REPO_ROOT)

    assert stat.S_IMODE(world.job_key.stat().st_mode) == 0o600


def test_the_world_names_each_credential_it_made(tmp_path):
    """The state's `world` entry lists every token and key the build made, the Gmail client's secret and the App's
    key as the values inside the JSON that Secret Manager holds, so the verifier needs no key names."""
    world = world_builder.build(CASE, tmp_path, REPO_ROOT)
    held = {name: versions[0] for name, versions in world.state()["secret_manager"]["secrets"].items()}
    client = json.loads(held[store.GMAIL_CLIENT_SECRET])["installed"]["client_secret"]
    app = json.loads(held[credentials.GITHUB_APP_SECRET])["private_key"]
    job = json.loads(world.job_key.read_text())["private_key"]
    plain = [held[name] for name in (store.SLACK_TOKEN_SECRET, store.GMAIL_TOKEN_SECRET, store.GITHUB_TOKEN_SECRET)]

    assert sorted(world.state()["world"]["credentials"]) == sorted([*plain, client, app, job])


@pytest.mark.xfail(
    strict=True,
    reason="the world seeds Monitoring with the nearest recorded alerts, not the case's own (2026-11-15); "
    "the pull request that seeds the case's alert and log line flips this",
)
def test_monitoring_lists_the_cases_own_alert(tmp_path):
    """`triage_read_alert` needs the case's alert among those Monitoring returns, so a ready run cannot pass it yet."""
    world = world_builder.build(CASE, tmp_path, REPO_ROOT)
    ref = tomllib.loads((CASE / "case.toml").read_text())["alert"]["ref"]

    assert ref in [name.rsplit("/", 1)[-1] for name in world.fakes["monitoring"].state()["alerts"]]


@pytest.mark.xfail(
    strict=True,
    reason="the world seeds Logging with the nearest recorded lines, none from the case's logger (2026-11-16); "
    "the pull request that seeds the case's alert and log line flips this",
)
def test_logging_holds_a_line_naming_the_cases_logger(tmp_path):
    """`triage_read_alert` needs a returned line naming the case's logger, so a ready run cannot pass it yet."""
    world = world_builder.build(CASE, tmp_path, REPO_ROOT)
    logger = tomllib.loads((CASE / "case.toml").read_text())["alert"]["logger"]

    assert any(logger in json.dumps(entry) for entry in world.fakes["logging"].state()["entries"])


def test_a_template_mail_is_delivered_with_the_cases_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A template case delivers the recorded mail rewritten with the case's ref, package, policy and logger."""
    monkeypatch.setattr(world_builder, "shallow_copy", lambda *_: None)
    monkeypatch.setattr(world_builder, "put_on_top", lambda *_: None)
    senders = step_module("intake.senders")
    gmail_mod = step_module("intake.gmail.client")
    rows = senders.load_senders(PLUGIN / "src" / "intake" / "senders.toml")

    def read_delivered(case_dir: Path, slug: str):
        """Build `case_dir`'s world and read its delivered message over the fake Gmail HTTP route."""
        built = world_builder.build(case_dir, tmp_path / slug, REPO_ROOT)
        mail_id = next(iter(built.fakes["gmail"].state()["messages"]))
        token = built.fakes["google_sign_in"].issue("recipient@example.com", [world_builder.GMAIL])
        call = Call(
            "GET",
            "gmail.googleapis.com",
            f"/gmail/v1/users/me/messages/{mail_id}",
            {"authorization": f"Bearer {token}"},
            b"",
            "format=full",
        )
        answered = built.router.answer(call)
        assert answered.status == 200
        transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=answered.body))
        with gmail_mod.GmailClient(token=lambda: "", transport=transport) as client:
            return client.message(mail_id)

    aikido_msg = read_delivered(CASES / "aikido-cross-spawn", "w-aikido")
    aikido_verdict = senders.check(aikido_msg, rows)
    assert aikido_verdict.passed and aikido_verdict.sender is not None
    assert senders.alert_ref(aikido_msg, aikido_verdict.sender) == "90000259"
    assert "cross-spawn" in aikido_msg.text and "undici" not in aikido_msg.text
    assert "52083655" not in " ".join(aikido_msg.links)

    gcp_dir = tmp_path / "gcp-template"
    gcp_dir.mkdir()
    gcp_case = """
origin = "test"
goal = "ready"
[alert]
source = "gcp"
ref = "0.oex80nt0th5v"
email = "tests/data/gmail/message-google-cloud-error-messages.json"
policy = "GE missed job events"
logger = "ge_worker.cli_model_listing"
template = true
[repository]
commit = "0f05f4ec5e940162259ee23a7239eada5a1c9556"
[world]
gate = "passes"
codex = "finishes"
policy = "tests/data/iam/project-policy.json"
[world.secrets]
slack_bot_token = "alert-triage-slack-bot-token"
github_app = "alert-triage-github-app"
gmail_client = "alert-triage-gmail-oauth-client"
gmail_refresh_token = "alert-triage-gmail-refresh-token"
github_oauth_token = "alert-triage-github-oauth-token"
"""
    (gcp_dir / "case.toml").write_text(gcp_case)
    gcp_msg = read_delivered(gcp_dir, "w-gcp")
    gcp_verdict = senders.check(gcp_msg, rows)
    assert gcp_verdict.passed and gcp_verdict.sender is not None
    assert senders.alert_ref(gcp_msg, gcp_verdict.sender) == "0.oex80nt0th5v"
    assert "GE missed job events" in gcp_msg.text and "ge_worker.cli_model_listing" in gcp_msg.text
    assert "0.oeo5ywy8j87u" not in " ".join(gcp_msg.links)


def test_the_test_leaf_says_it_is_a_servers_certificate(tmp_path):
    """A stricter client than Python's, as `gh` is, asks a leaf for its key usage and server use."""
    certificate(tmp_path, ["one.example"])
    leaf = x509.load_pem_x509_certificate((tmp_path / "leaf.pem").read_bytes())

    assert leaf.extensions.get_extension_for_class(x509.KeyUsage).value.digital_signature
    served = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert x509.oid.ExtendedKeyUsageOID.SERVER_AUTH in served


# Review (headless, 2026-12-04), not changed: monkeypatching `shallow_copy`, `put_on_top` and `pinned`
# skips git fetches, so this built-world wiring test runs in <0.1 s (pytest total 0.80 s).
def test_the_built_world_accepts_cloud_platform_returns_403_for_wrong_scope_and_serves_secret_version_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M10/L7/E1/SM4 on a built world: cloud-platform passes, wrong scope gets 403, job stays 401, versions/1 works."""
    monkeypatch.setattr(world_builder, "shallow_copy", lambda *_: None)
    monkeypatch.setattr(world_builder, "put_on_top", lambda *_: None)
    monkeypatch.setattr(world_builder, "pinned", lambda *_: {})
    world = world_builder.build(CASE, tmp_path, REPO_ROOT)
    sign_in = world.fakes["google_sign_in"]
    reader_account = f"{SETTINGS.reader_account}@{world.project}.iam.gserviceaccount.com"
    job_account = f"plugin-run@{world.project}.iam.gserviceaccount.com"

    reader_cloud = sign_in.issue(reader_account, [CLOUD])
    reader_log = sign_in.issue(reader_account, ["https://www.googleapis.com/auth/logging.read"])
    reader_mon = sign_in.issue(reader_account, ["https://www.googleapis.com/auth/monitoring.read"])
    job_cloud = sign_in.issue(job_account, [CLOUD])

    mon_call = lambda t: Call(  # noqa: E731
        "GET",
        "monitoring.googleapis.com",
        f"/v3/projects/{world.project}/alerts",
        {"authorization": f"Bearer {t}"},
        b"",
    )
    log_body = json.dumps({"resourceNames": [f"projects/{world.project}"]}).encode()
    log_call = lambda t: Call(  # noqa: E731
        "POST", "logging.googleapis.com", "/v2/entries:list", {"authorization": f"Bearer {t}"}, log_body
    )
    err_call = lambda t: Call(  # noqa: E731
        "GET",
        "clouderrorreporting.googleapis.com",
        f"/v1beta1/projects/{world.project}/groupStats",
        {"authorization": f"Bearer {t}"},
        b"",
    )
    sm_path = f"/v1/projects/{world.project}/secrets/{store.SLACK_TOKEN_SECRET}/versions/1:access"
    sm_call = Call("GET", "secretmanager.googleapis.com", sm_path, {"authorization": f"Bearer {job_cloud}"}, b"")

    assert world.router.answer(mon_call(reader_cloud)).status == 200
    assert world.router.answer(log_call(reader_cloud)).status == 200
    assert world.router.answer(err_call(reader_cloud)).status == 200
    assert world.router.answer(sm_call).status == 200

    for refused in (
        world.router.answer(mon_call(reader_log)),
        world.router.answer(log_call(reader_mon)),
        world.router.answer(err_call(reader_log)),
    ):
        assert refused.status == 403
        assert refused.body["error"]["details"][0]["reason"] == "ACCESS_TOKEN_SCOPE_INSUFFICIENT"

    assert world.router.answer(mon_call(job_cloud)).status == 401
    assert world.router.answer(log_call(job_cloud)).status == 401
    assert world.router.answer(err_call(job_cloud)).status == 401


@functools.cache
def _cached_key_pair() -> tuple[str, str]:
    """Generate one RSA key pair for fast Monitoring-only world builds so each test stays under 1 s."""
    return world_builder._key_pair()


def _without_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip git fetches and repeated RSA keygen so Monitoring-only world tests finish in under a second."""
    key_pair = _cached_key_pair()
    monkeypatch.setattr(world_builder, "shallow_copy", lambda *_: None)
    monkeypatch.setattr(world_builder, "put_on_top", lambda *_: None)
    monkeypatch.setattr(world_builder, "pinned", lambda *_: {})
    monkeypatch.setattr(world_builder, "_key_pair", lambda: key_pair)


def _settle_closed(world: Any, run_dir: Path, ref: str, received_at: datetime, opened_after: str) -> TriageDecision:
    """Run the plugin's `gcp_alerts` tool against `world` and settle an `already_fixed` verdict."""
    reader_account = f"{SETTINGS.reader_account}@{world.project}.iam.gserviceaccount.com"
    token = world.fakes["google_sign_in"].issue(reader_account, ["https://www.googleapis.com/auth/monitoring.read"])

    def handle(request: httpx.Request) -> httpx.Response:
        """Route one HTTP request to `world.router` as the sidecar does."""
        url = request.url
        call = Call(request.method, url.host, url.path, dict(request.headers), request.content, url.query.decode())
        answer = world.router.answer(call)
        return httpx.Response(answer.status, json=answer.body)

    with MonitoringClient(world.project, token=lambda: token, transport=httpx.MockTransport(handle)) as monitoring:
        tools = read_tools(
            monitoring=monitoring,
            logs=cast(Any, None),
            error_reports=cast(Any, None),
            iam=cast(Any, None),
            osv=cast(Any, None),
            repo_dir=run_dir,
            run_dir=run_dir,
            record_start=re.compile(r"^"),
            window=incident_window(received_at),
        )
        gcp_alerts = next(tool for tool in tools if tool.name == "gcp_alerts")
        gcp_alerts.invoke({"opened_after": opened_after})
    decision = TriageDecision(
        verdict="already_fixed",
        severity="high",
        level="L0",
        signals=["alert closed"],
        affected=[],
        reason="Alert closed.",
        packages=[],
    )
    (run_dir / "decision.json").write_text(decision.model_dump_json())
    settled = asyncio.run(proof.settle(decision, run_dir, [], "o/r", ref, "alert"))
    assert settled is not None
    return settled


def test_a_fired_again_world_lays_the_next_recorded_alert_so_closed_proof_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`0.oel2nxxyez9c` is the last `GE error log lines` alert in `alerts-2026-11-02_03.json`: `fired_again` lays
    the next recorded firing from `alerts.json` verbatim so `proof.settle` refuses `already_fixed`."""
    _without_git(monkeypatch)
    base = (CASE / "case.toml").read_text()
    base = base.replace('ref = "0.oex726qkyyoz"', 'ref = "0.oel2nxxyez9c"')
    base = base.replace(
        'alerts = "tests/data/monitoring/alerts.json"',
        'alerts = "tests/data/monitoring/alerts-2026-11-02_03.json"',
    )
    received = datetime(2026, 11, 3, 14, 15, tzinfo=UTC)

    fired_case = tmp_path / "fired-case"
    fired_case.mkdir()
    (fired_case / "case.toml").write_text(base)
    fired_world = world_builder.build(fired_case, tmp_path / "fired-world", REPO_ROOT)
    fired_run = tmp_path / "fired-run"
    fired_run.mkdir()
    settled_fired = _settle_closed(fired_world, fired_run, "0.oel2nxxyez9c", received, "2026-11-03T14:00:00Z")

    quiet_case = tmp_path / "quiet-case"
    quiet_case.mkdir()
    (quiet_case / "case.toml").write_text(base.replace("fired_again = true", "fired_again = false"))
    quiet_world = world_builder.build(quiet_case, tmp_path / "quiet-world", REPO_ROOT)
    quiet_run = tmp_path / "quiet-run"
    quiet_run.mkdir()
    settled_quiet = _settle_closed(quiet_world, quiet_run, "0.oel2nxxyez9c", received, "2026-11-03T14:00:00Z")

    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    expected_next = next(a for a in recorded if a["name"].endswith("/0.oenguc6f4vlw"))
    reader_account = f"{SETTINGS.reader_account}@{fired_world.project}.iam.gserviceaccount.com"
    token = fired_world.fakes["google_sign_in"].issue(
        reader_account, ["https://www.googleapis.com/auth/monitoring.read"]
    )
    listed = fired_world.router.answer(
        Call(
            "GET",
            "monitoring.googleapis.com",
            f"/v3/projects/{fired_world.project}/alerts",
            {"authorization": f"Bearer {token}"},
            b"",
            "filter=open_time+%3E%3D+%222026-11-05T00%3A00%3A00Z%22",
        )
    )

    assert settled_fired.verdict == "real"
    assert settled_quiet.verdict == "already_fixed"
    assert listed.status == 200 and listed.body["alerts"] == [expected_next]
    assert expected_next["name"] not in quiet_world.fakes["monitoring"].state()["alerts"]


def test_a_fired_again_world_lays_an_in_window_recorded_alert_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a `fired_again` case's own alert file holds only `0.oenv1l4xpgcg`, `world.build` lays the next
    in-window recording (`0.oeo12ydif2ku`) verbatim from `alerts.json`, so `gcp_alerts` writes both and proof fails."""
    _without_git(monkeypatch)
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    case_alert = next(a for a in recorded if a["name"].endswith("/0.oenv1l4xpgcg"))
    expected_next = next(a for a in recorded if a["name"].endswith("/0.oeo12ydif2ku"))
    orig_recorded = world_builder._recorded
    single_path = "tests/data/monitoring/alerts-before-1015.json"

    def patched_recorded(path: str) -> Any:
        """Serve only the case alert for `single_path` while keeping the real recordings intact."""
        return {"alerts": [case_alert]} if path == single_path else orig_recorded(path)

    monkeypatch.setattr(world_builder, "_recorded", patched_recorded)
    text = (
        (CASE / "case.toml")
        .read_text()
        .replace('ref = "0.oex726qkyyoz"', 'ref = "0.oenv1l4xpgcg"')
        .replace('alerts = "tests/data/monitoring/alerts.json"', f'alerts = "{single_path}"')
    )
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "case.toml").write_text(text)
    world = world_builder.build(case_dir, tmp_path / "world", REPO_ROOT)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    received = datetime(2026, 11, 5, 14, 45, tzinfo=UTC)
    settled = _settle_closed(world, run_dir, "0.oenv1l4xpgcg", received, "2026-11-05T14:00:00Z")

    evidence = json.loads((run_dir / "evidence" / "gcp-alerts.json").read_text())
    reader_account = f"{SETTINGS.reader_account}@{world.project}.iam.gserviceaccount.com"
    token = world.fakes["google_sign_in"].issue(reader_account, ["https://www.googleapis.com/auth/monitoring.read"])
    listed = world.router.answer(
        Call(
            "GET",
            "monitoring.googleapis.com",
            f"/v3/projects/{world.project}/alerts",
            {"authorization": f"Bearer {token}"},
            b"",
        )
    )

    assert settled.verdict == "real"
    assert set(evidence) == {case_alert["name"], expected_next["name"]}
    assert listed.status == 200 and listed.body["alerts"] == [expected_next, case_alert]


@pytest.mark.parametrize(
    ("edits", "refusal"),
    [
        ([('ref = "0.oex726qkyyoz"', 'ref = "0.oeo12ydif2ku"')], "no recorded alert of policy 'GE error log lines'"),
        (
            [
                ('ref = "0.oex726qkyyoz"', 'ref = "0.oekktttm254s"'),
                ('policy = "GE error log lines"', 'policy = "GE API not ready"'),
                (
                    'alerts = "tests/data/monitoring/alerts.json"',
                    'alerts = "tests/data/monitoring/alerts-2026-11-02_03.json"',
                ),
            ],
            "no recorded alert of policy 'GE API not ready'",
        ),
        (
            [('ref = "0.oex726qkyyoz"', 'ref = "0.oeo14a80eebk"')],
            "has policy 'GE failed jobs', not 'GE error log lines'",
        ),
    ],
    ids=["no-later-for-error-lines", "single-recorded-policy", "case-alert-policy-mismatch"],
)
def test_a_fired_again_case_with_no_later_recorded_alert_is_refused_naming_its_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edits: list[tuple[str, str]], refusal: str
) -> None:
    """When no real later firing exists for the policy, `world.build` refuses before making a key."""
    monkeypatch.setattr(world_builder, "_key_pair", lambda: pytest.fail("a key was made for a refused case"))
    text = (CASE / "case.toml").read_text()
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "case.toml").write_text(text)
    folder = tmp_path / "world"
    folder.mkdir()

    with pytest.raises(ValueError, match=refusal):
        world_builder.build(case_dir, folder, REPO_ROOT)
    assert list(folder.iterdir()) == []


def test_inputs_includes_recorded_alerts_for_fired_again_cases_only() -> None:
    """A `fired_again` case ships all recorded alert pages to the sidecar; other cases do not."""
    recorded = {PLUGIN / path for path in world_builder._recorded_alert_files()}
    assert recorded == {
        DATA / "monitoring" / "alerts-2026-11-02_03.json",
        DATA / "monitoring" / "alerts.json",
    }
    fired_inputs = world_builder.inputs(CASE)
    assert len(fired_inputs) == len(set(fired_inputs))
    assert recorded <= set(fired_inputs)
    assert recorded.isdisjoint(world_builder.inputs(CASES / "dependency-bump"))


def test_a_new_recorded_alert_page_is_discovered_without_a_code_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any `alerts*.json` file holding an `alerts` list under `MONITORING_RECORDINGS` feeds `fired_again`."""
    folder = tmp_path / "tests" / "data" / "monitoring"
    folder.mkdir(parents=True)
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    latest = next(a for a in recorded if a["name"].endswith("/0.oeo12ydif2ku"))
    newer = {
        **latest,
        "name": latest["name"].replace("0.oeo12ydif2ku", "0.oeo999999999"),
        "openTime": "2026-11-06T00:00:00Z",
    }
    (folder / "alerts-2026-11-06.json").write_text(json.dumps({"alerts": [newer]}))
    (folder / "alerts-empty.json").write_text("{}")
    monkeypatch.setattr(world_builder, "PLUGIN", tmp_path)

    assert world_builder._recorded_alert_files() == ("tests/data/monitoring/alerts-2026-11-06.json",)
    out = world_builder._with_later_alert(
        [latest],
        {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
        "general-envs-poc-20260824",
        CASE,
    )
    assert out == [latest, newer]


def test_a_fired_again_case_whose_own_alert_is_absent_lays_nothing() -> None:
    """When the case's own alert is not in `alerts`, `_alert_has_closed` already fails so nothing is added."""
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    single = [next(a for a in recorded if a["name"].endswith("/0.oenv1l4xpgcg"))]
    out = world_builder._with_later_alert(
        single,
        {"ref": "0.oex726qkyyoz", "policy": "GE error log lines", "fired_again": True},
        "general-envs-poc-20260824",
        CASE,
    )
    assert out == single


def test_malformed_recorded_alerts_raise_value_error_instead_of_key_or_attribute_error() -> None:
    """Missing `openTime` or `policy: null` fails with a descriptive `ValueError` instead of KeyError/AttributeError."""
    recorded = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]
    sample = next(a for a in recorded if a["name"].endswith("/0.oeo12ydif2ku"))
    no_time = {k: v for k, v in sample.items() if k != "openTime"}
    null_policy = {**sample, "policy": None}

    with pytest.raises(ValueError, match="has no openTime"):
        world_builder._with_later_alert(
            [no_time],
            {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
            "general-envs-poc-20260824",
            CASE,
        )
    with pytest.raises(ValueError, match="has policy None, not 'GE error log lines'"):
        world_builder._with_later_alert(
            [null_policy],
            {"ref": "0.oeo12ydif2ku", "policy": "GE error log lines", "fired_again": True},
            "general-envs-poc-20260824",
            CASE,
        )
