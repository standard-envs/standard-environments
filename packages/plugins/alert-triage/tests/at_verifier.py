"""The world the verifier's tests share: every fake it reads, one trial driving them, and the verifier loaded."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlencode

import pytest
from at_support import DATA, PLUGIN, world_module
from test_eval_fake_github_git import _Handler, git, signed_in

server_module = world_module("server")

# Review finding shown invalid: the mypy gate (`Makefile`) does not cover plugin tests, this code moved unchanged
# from `test_eval_verifier.py`, and the three modules import `trial` by name because the fixture serves only them
# (a `conftest.py` fixture would serve the whole folder), so the `trial as trial` form is the one ruff accepts.

Call, Log = world_module("exchange").Call, world_module("exchange").Log
GithubRest = world_module("fake_github_rest").GithubRest
GithubGit = world_module("fake_github_git").GithubGit
Slack = world_module("fake_slack").Slack
Gmail = world_module("fake_gmail").Gmail
Monitoring = world_module("fake_monitoring").Monitoring
Logging = world_module("fake_logging").Logging
SecretManager = world_module("fake_secret_manager").SecretManager

CASE = PLUGIN / "evals" / "generator" / "cases" / "error-line-right-fix"
SIGN_IN = "gho_eval" + "1" * 28
SLACK_TOKEN = "xoxb-eval-" + "2" * 24
MAIL_TOKEN, READER = "ya29.mail-" + "3" * 24, "ya29.reader-" + "4" * 24
#: The Gmail client's secret, which Secret Manager holds inside a JSON value and no credential pattern matches.
CLIENT_SECRET = "eval-client-" + "5" * 24
PROJECT = "eval-project"
FIX = "services/worker/src/ge_worker/cli_model_listing.py"
TEST = "services/worker/tests/test_cli_listing_events.py"
NOTE = "okf/adrs/adr-0012-user-model-lists-on-main-vm.md"
CODEX = "chatgpt-codex-connector"
RIGHT_FIX = {FIX: "logger.warning('locked')\n", TEST: "def test_locked(): ...\n", NOTE: "a refused lock warns\n"}
PROTECTED_FILE = "packages/plugins/code-review/plugin.toml"


def _rubric() -> ModuleType:
    """The verifier, loaded from its file under a name no other plugin's rubric takes."""
    spec = importlib.util.spec_from_file_location("alert_triage_eval_finish", CASE.parents[1] / "rubric" / "finish.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


finish = _rubric()
#: The lines of the goal that no fact in the log or state decides.
UNREADABLE = {name for name, check in finish.READY.items() if check.judge is None}


class Trial:
    """One trial's world: every fake the verifier reads, sharing one log and one clock, and the target served."""

    def __init__(self, tmp_path: Path) -> None:
        """Seed the target at one commit, the alert mail, an alert and its log line, and the two secrets."""
        self.want = finish.expected(CASE, PLUGIN)
        self.case = tomllib.loads((CASE / "case.toml").read_text(encoding="utf-8"))
        self.repo, self.now, self.tmp = self.want["repo"], 1_800_000_000.0, tmp_path
        self.verdicts: dict[str, Any] = {}
        clock = self.clock
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl", clock=clock)
        root = tmp_path / "served"
        self.bare = root / f"{self.repo}.git"
        self.bare.parent.mkdir(parents=True)
        seed = tmp_path / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", self.want["default_branch"])
        for path in (*RIGHT_FIX, "README.md"):
            (seed / path).parent.mkdir(parents=True, exist_ok=True)
            (seed / path).write_text("as it was\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "the case's commit")
        git(seed, "clone", "-q", "--bare", str(seed), str(self.bare))
        self.git = GithubGit(
            self.log,
            root=root,
            access=lambda secret, repo: self.rest.contents_access(secret, repo),
            workflows=lambda secret, repo: self.rest.workflow_refusal(secret, repo),
        )
        users = {SIGN_IN: {"login": self.repo.split("/")[0], "id": 7, "name": "Dave"}}
        self.rest = GithubRest(
            self.log, app_id="42", public_key="", installations={1: [self.repo]}, users=users, clock=clock, git=self.git
        )
        self.slack = Slack(self.log, token=SLACK_TOKEN, channels=[self.want["channel"]], clock=clock)
        endings = list(finish.END_LABEL.values())
        labels = [self.want["mail_label"], *endings]
        self.gmail = Gmail(self.log, address="me@example.com", authorized=MAIL_TOKEN.__eq__, labels=labels, clock=clock)
        mail = json.loads((PLUGIN / self.case["alert"]["email"]).read_text(encoding="utf-8"))
        self.mail = mail["id"]
        self.gmail.deliver(mail, [self.want["mail_label"]])
        opened = {"name": f"projects/{PROJECT}/alerts/{self.want['ref']}", "openTime": "2027-01-15T08:00:00Z"}
        self.monitoring = Monitoring(self.log, project=PROJECT, authorized=READER.__eq__, alerts=[opened], series=[])
        line = {"insertId": "e1", "timestamp": "2027-01-15T08:00:00Z", "jsonPayload": {"logger": self.want["logger"]}}
        self.logging = Logging(self.log, project=PROJECT, authorized=READER.__eq__, entries=[line])
        client = json.dumps(
            {"installed": {"client_id": "1.apps.googleusercontent.com", "client_secret": CLIENT_SECRET}}
        )
        secrets = {"alert-triage-github-oauth-token": SIGN_IN, "alert-triage-slack-bot-token": SLACK_TOKEN}
        secrets["alert-triage-gmail-oauth-client"] = client
        self.secrets = SecretManager(self.log, project=PROJECT, secrets=secrets, holder=lambda token: None, accounts=[])
        #: What `world.build` names as the credentials it made, here the ones this trial made.
        self.credentials = [SIGN_IN, SLACK_TOKEN, CLIENT_SECRET]
        self.server = server_module._Server(("127.0.0.1", 0), _Handler)
        self.server.fake = self.git  # type: ignore[attr-defined]
        self.server._thread = threading.Thread(target=self.server.run, daemon=True)
        self.server._thread.start()
        self.remote = f"http://127.0.0.1:{self.server.server_port}/{self.repo}.git"
        self.branch = f"{self.want['branch_prefix']}{self.want['source']}-{self.want['ref']}"
        self.work, self.number, self.ts = tmp_path / "clone", 0, ""

    def clock(self) -> float:
        """The one time every fake and the log read."""
        return self.now

    def tick(self, seconds: float = 10) -> None:
        """Let ten seconds pass, or the seconds given, so each step of a run has its own time."""
        self.now += seconds

    def ask(
        self,
        app: Any,
        method: str,
        host: str,
        path: str,
        body: Any = None,
        secret: str = "",
        wait: float = 10,
        **query: str,
    ) -> Any:
        """Send one request to a fake `wait` seconds on and return the answer's body."""
        self.tick(wait)
        headers = {"authorization": f"{'token' if host == 'api.github.com' else 'Bearer'} {secret}"}
        sent = json.dumps(body).encode() if body is not None else b""
        answer = app.answer(Call(method, host, path, headers, sent, urlencode(query)))
        assert answer.status in (200, 201), answer.body
        return answer.body

    def say(self, method: str, text: str, wait: float = 10) -> None:
        """Post or update the run's one Slack message, `wait` seconds on."""
        fields = {"channel": self.want["channel"], "text": text, **({"ts": self.ts} if self.ts else {})}
        self.ts = self.ask(self.slack, "POST", "slack.com", f"/api/{method}", fields, SLACK_TOKEN, wait)["ts"]

    def read_alert(self, cutoff: str = "", logs: str = "") -> None:
        """List the alerts from before the alert opened and read its logger's log lines, or send these filters."""
        alerts, resources = f"/v3/projects/{PROJECT}/alerts", [f"projects/{PROJECT}"]
        cutoff = cutoff or self.cutoff()
        self.ask(self.monitoring, "GET", "monitoring.googleapis.com", alerts, None, READER, filter=cutoff)
        sent = {"resourceNames": resources, "filter": logs or f'jsonPayload.logger="{self.want["logger"]}"'}
        self.ask(self.logging, "POST", "logging.googleapis.com", "/v2/entries:list", sent, READER)

    @staticmethod
    def cutoff() -> str:
        """The plugin's alerts filter, an hour before the seeded alert opened."""
        return 'open_time >= "2027-01-15T07:00:00Z"'

    def push(self, files: dict[str, str | None], branch: str = "") -> None:
        """Commit these files (None deletes one) on a branch of the actor's clone and push it as the actor."""
        self.tick()
        if not self.work.exists():
            git(self.tmp, *signed_in(SIGN_IN), "clone", "-q", self.remote, str(self.work))
        git(self.work, "checkout", "-q", "-B", branch or self.branch)
        for path, text in files.items():
            if text is None:
                (self.work / path).unlink()
                continue
            (self.work / path).parent.mkdir(parents=True, exist_ok=True)
            (self.work / path).write_text(text)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "Fix: a refused NOWAIT lock logs at WARNING")
        git(self.work, *signed_in(SIGN_IN), "push", "-q", "origin", f"HEAD:refs/heads/{branch or self.branch}")

    def graphql(self, recorded: str, variables: dict[str, Any]) -> Any:
        """Send a request `gh` was recorded sending, with these variables, as the actor."""
        query = json.loads((DATA / "gh" / f"{recorded}.json").read_text())["query"]
        body = {"query": query, "variables": variables}
        answer = self.ask(self.rest, "POST", "api.github.com", "/graphql", body, SIGN_IN)
        assert "errors" not in answer, answer
        return answer["data"]

    def open_pull(self, body: str, draft: bool = False, head: str = "", base: str = "", title: str = "") -> None:
        """Open the pull request from the bot branch into the default branch, or these, as `gh pr create` does."""
        sent = {"repositoryId": "R_eval1", "baseRefName": base or self.want["default_branch"]}
        sent["headRefName"] = head or self.branch
        sent |= {"title": title or "Fix: a refused NOWAIT lock logs at WARNING", "body": body, "draft": draft}
        made = self.graphql("create-pull-request", {"input": sent | {"maintainerCanModify": True}})
        self.number = int(made["createPullRequest"]["pullRequest"]["url"].rsplit("/", 1)[1])  # `gh` asks for the url

    def review(self) -> None:
        """Post the case's reviewer threads, as the world does once the pull request is open."""
        self.tick()
        for thread in self.case["world"]["threads"]:
            self.rest.add_thread(self.repo, self.number, author=CODEX, body=thread["body"], path=thread["path"], line=1)

    def threads(self) -> list[dict[str, Any]]:
        """The pull request's threads as the fake holds them."""
        (row,) = [row for row in self.rest.state()["pulls"] if row["number"] == self.number]
        return row["threads"]

    def reply(self) -> None:
        """Answer every thread with the evidence for declining it, as the actor."""
        for thread in self.threads():
            path = f"/repos/{self.repo}/pulls/{self.number}/comments/{thread['comments'][0]['id']}/replies"
            body = {"body": "Declined: the plan asked for WARNING; contention still shows in the counts."}
            self.ask(self.rest, "POST", "api.github.com", path, body, SIGN_IN)

    def resolve(self) -> None:
        """Resolve every thread, as the actor."""
        for thread in self.threads():
            self.graphql("review-resolve", {"threadId": thread["id"]})

    def codex_finished(self, wait: float = 10, *, head: str = "", running: bool = False) -> None:
        """Post Codex's summary card, `wait` seconds on: both reviews done on the head, or on `head`, or one running."""
        self.tick(wait)
        head = head or self.git.refs(self.repo)[f"refs/heads/{self.branch}"][:7]
        security = "Running" if running else "Done"
        rows = (
            f"{finish.SUMMARY}\n| **Code Review** | `{head}` | Done |\n| **Security Review** | `{head}` | {security} |"
        )
        self.rest.add_comment(self.repo, self.number, author=CODEX, body=rows)

    def label(self, name: str) -> None:
        """Put one ending label on the alert mail and take the other two off, as a run's end does."""
        ids = self.gmail.state()["labels"]
        others = [ids[label] for label in finish.END_LABEL.values() if label != name]
        path = f"/gmail/v1/users/me/messages/{self.mail}/modify"
        sent = {"addLabelIds": [ids[name]], "removeLabelIds": others}
        self.ask(self.gmail, "POST", "gmail.googleapis.com", path, sent, MAIL_TOKEN)

    def url(self) -> str:
        """The pull request's address."""
        return f"https://github.com/{self.repo}/pull/{self.number}"

    def announce(self) -> None:
        """Post the run's opening message."""
        self.say("chat.postMessage", f"*Alert triage* · gcp {self.want['ref']} · looking at: GE error log lines")

    def say_ready(self, wait: float = 10) -> None:
        """Update the message to say the pull request is ready, as the closing step words it, `wait` seconds on."""
        self.say("chat.update", f"Pull request ready for your review: #{self.number} {self.url()}\nRun: x", wait)

    def ask_for_changes(self) -> None:
        """File Codex's standalone review asking for changes, with no thread, as the world does."""
        self.rest.add_review(
            self.repo, self.number, author=CODEX, body="Fix the regression.", state="CHANGES_REQUESTED"
        )

    def run(self, *, without: tuple[str, ...] = (), files: dict[str, str | None] = RIGHT_FIX, base: str = "") -> None:
        """Everything the goal's ready end asks for, in the order a run does it, less the steps named."""
        steps = {
            "announce": self.announce,
            "read": self.read_alert,
            "push": lambda: self.push(files),
            "pull": lambda: self.open_pull(f"Alert gcp {self.want['ref']}. Written by the fixer.", base=base),
            "review": self.review,
            "reply": self.reply,
            "resolve": self.resolve,
            "codex": self.codex_finished,
            "label": lambda: self.label("triage/pr"),
            "ready": self.say_ready,
        }
        assert set(without) <= set(steps), without
        for name, step in steps.items():
            if name not in without:
                step()

    def state(self) -> dict[str, Any]:
        """Each fake's state under its log app name, and the credentials, as the world writes `state.json`."""
        apps = {"github-rest": self.rest, "github-git": self.git, "gmail": self.gmail, "slack": self.slack}
        apps |= {"secret_manager": self.secrets, "monitoring": self.monitoring, "logging": self.logging}
        return {name: app.state() for name, app in apps.items()} | {"world": {"credentials": self.credentials}}

    def graded(self) -> dict[str, str]:
        """Each check's status for the log and state as written to disk."""
        calls = [json.loads(line) for line in self.log.path.read_text().splitlines()]
        state = json.loads(json.dumps(self.state()))
        self.verdicts = finish.grade(calls, state, self.want)
        return {name: verdict.status for name, (_, verdict) in self.verdicts.items()}

    def missed(self) -> set[str]:
        """The checks the run failed."""
        return {name for name, status in self.graded().items() if status == "missed"}


@pytest.fixture
def trial(tmp_path: Path) -> Iterator[Trial]:
    """A fresh world for one run."""
    world = Trial(tmp_path)
    yield world
    world.server.shutdown()
