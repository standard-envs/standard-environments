"""The trusted `before` step: the target cloned with a read token, each role handed only what it may hold."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest
from step_world import ALERT, make_world, step_module

from ge_core.plugin_exec import _place

APP_CREDENTIALS = "app-private-key-SENTINEL-0001"
SLACK_TOKEN = "xoxb-SLACK-SENTINEL-0002"
READ_TOKEN = "read-token-SENTINEL-0003"
GOOGLE_TOKEN = "google-reader-SENTINEL-0004"
OAUTH_TOKEN = "gho_OAUTH-SENTINEL-0005"


class Seen:
    """What `before` did outside the files it returned."""

    def __init__(self) -> None:
        """Start with nothing permitted, cloned, posted or read."""
        self.permissions: list[dict[str, str]] = []
        self.cloned: list[tuple[str, str]] = []
        self.posted: list[str] = []
        self.reader: list[tuple[str, str]] = []
        self.secrets: dict[str, str] = {}


@pytest.fixture
def world(tmp_path):
    """A world whose step clone is removed, so `before` has to clone it itself."""
    made = make_world(tmp_path)
    subprocess.run(["rm", "-rf", str(made.clone)], check=True)
    return made


@pytest.fixture
def seen(world, monkeypatch) -> Seen:
    """Secret Manager, GitHub, Google and Slack replaced; the clone is real, from the local origin."""
    state = Seen()
    opening, slack = step_module("step.opening"), step_module("step.slack")
    secrets = {"alert-triage-github-app": APP_CREDENTIALS, "alert-triage-slack-bot-token": SLACK_TOKEN}

    class App:
        """A GitHub App that records the permissions asked for and returns the read token."""

        def __init__(self, credentials: str) -> None:
            """Check the credentials are the ones read from Secret Manager."""
            assert credentials == APP_CREDENTIALS

        def token(self, repo: str, permissions: dict[str, str]) -> str:
            """Record the permissions asked for and return the read token."""
            state.permissions.append(permissions)
            return READ_TOKEN

    class Client:
        """A Slack client that records what is posted and returns a fixed timestamp."""

        def __init__(self, token: str, channel: str) -> None:
            """Check the bot token is the one read from Secret Manager."""
            assert token == SLACK_TOKEN

        def post(self, text: str) -> str:
            """Record the text and return a fixed message timestamp."""
            state.posted.append(text)
            return "1794175346.192179"

    def clone(target, token, dest):
        """Record the repository and token, then clone the local origin into `dest`."""
        state.cloned.append((target.repo, token))
        subprocess.run(["git", "clone", "-q", str(world.origin), str(dest)], check=True)

    def reader(project: str, account: str) -> str:
        """Record the project and account and return the Google reader token."""
        state.reader.append((project, account))
        return GOOGLE_TOKEN

    def read(ctx, name: str) -> str:  # noqa: ANN001
        """A stored secret, or the store's own error for one not made yet."""
        if name not in secrets:
            raise opening.SecretError(f"reading secret {name} returned 404")
        return secrets[name]

    monkeypatch.setattr(opening, "read_secret", read)
    monkeypatch.setattr(
        opening, "identity", lambda http, token: ("octo", "Octo Cat", "42+octo@users.noreply.github.com")
    )
    state.secrets = secrets
    monkeypatch.setattr(slack, "read_secret", lambda ctx, name: secrets[name])
    monkeypatch.setattr(opening, "GithubApp", App)
    monkeypatch.setattr(slack, "Slack", Client)
    monkeypatch.setattr(opening, "clone", clone)
    monkeypatch.setattr(opening, "reader_token", reader)
    return state


def homes(world, files) -> dict[str, Path]:
    """Each role's HOME as the platform lays `before`'s files into it."""
    placed = {}
    for role, mapping in files.items():
        home = world.tmp / f"home-{role}"
        home.mkdir()
        _place(home, mapping)
        placed[role] = home
    return placed


def everything_in(home: Path) -> str:
    """All the text under a HOME, the clone's git files included."""
    return "\n".join(p.read_text(errors="replace") for p in home.rglob("*") if p.is_file() and not p.is_symlink())


def test_triage_gets_the_clone_and_its_read_tokens(world, seen):
    """Triage gets the clone and its read tokens."""
    files = step_module("step.opening").before(world.ctx)
    assert set(files) == {"triage", "executor"}
    triage = homes(world, files)["triage"]
    run = json.loads((triage / ".alert-triage/run.json").read_text())
    target = step_module("step.settings").load_settings().target
    assert run == {"target": target, "project": "proj", "github": READ_TOKEN, "google": GOOGLE_TOKEN}
    assert (triage / "repo/a.txt").read_text() == "one\n"


def test_before_a_github_sign_in_the_executor_gets_a_copy_of_the_clone_and_no_token(world, seen):
    """Until an admin signs in to GitHub on the card, the executor gets the clone only."""
    files = step_module("step.opening").before(world.ctx)
    assert set(files["executor"]) == {"repo"}
    executor = homes(world, files)["executor"]
    assert (executor / "repo/a.txt").exists() and not (executor / ".alert-triage").exists()
    text = everything_in(executor)
    assert READ_TOKEN not in text and GOOGLE_TOKEN not in text


def test_only_a_read_token_is_ever_minted_and_the_reader_is_a_service_account_of_its_own(world, seen):
    """Only a read token is ever minted and the reader is a service account of its own."""
    step_module("step.opening").before(world.ctx)
    assert seen.permissions == [{"contents": "read", "pull_requests": "read"}]
    opening = step_module("step.opening")
    row = opening.GRAPH / "targets" / f"{opening.load_settings().target}.toml"
    assert seen.cloned == [(opening.load_target(row).repo, READ_TOKEN)]
    assert seen.reader == [("proj", "alert-triage-reader")]


def test_a_value_the_step_keeps_is_in_no_home(world, seen):
    """A value the step keeps is in no home."""
    files = step_module("step.opening").before(world.ctx)
    for home in homes(world, files).values():
        text = everything_in(home)
        assert APP_CREDENTIALS not in text and SLACK_TOKEN not in text


def test_the_opening_message_says_what_the_run_is_looking_at(world, seen):
    """The opening message says what the run is looking at."""
    step_module("step.opening").before(world.ctx)
    assert seen.posted == ["*Alert triage* · aikido 52083655 · looking at: Critical issue: undici"]
    assert (world.ctx.work / "slack.json").read_text() == '{"ts": "1794175346.192179"}'


def test_alert_text_in_the_message_is_masked_and_cannot_mention_anyone(world, seen):
    """Alert text in the message is masked and cannot mention anyone."""
    text = step_module("step.opening").opening_text(
        {**ALERT, "subject": "<!channel> token ghp_" + "a1B2c3D4" * 5}, "52083655"
    )
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text and "ghp_" not in text


def test_the_step_keeps_the_clone_for_after(world, seen):
    """The step keeps the clone for after."""
    step_module("step.opening").before(world.ctx)
    assert (world.ctx.work / "repo/.git").is_dir()


def test_after_a_github_sign_in_both_actors_are_signed_in_to_gh(world, seen):
    """The card's OAuth token signs `gh` in for both roles (the fixer runs in triage's HOME) and git asks
    `gh` for it; triage's read token and Google token still never reach the executor."""
    seen.secrets["alert-triage-github-oauth-token"] = OAUTH_TOKEN
    files = step_module("step.opening").before(world.ctx)
    executor = homes(world, files)["executor"]
    assert f"oauth_token: {OAUTH_TOKEN}" in (executor / ".config/gh/hosts.yml").read_text()
    assert "!gh auth git-credential" in (executor / ".gitconfig").read_text()
    text = everything_in(executor)
    assert READ_TOKEN not in text and GOOGLE_TOKEN not in text
    assert files["triage"][".config/gh/hosts.yml"] == files["executor"][".config/gh/hosts.yml"]


def test_a_github_sign_in_that_github_refuses_still_runs_triage_with_no_login(world, seen, monkeypatch):
    """A revoked token (401 from GitHub's user read) must not fail every alert: the run goes on signed out,
    and an actor that has to push ends needs-you asking for a new sign-in."""
    seen.secrets["alert-triage-github-oauth-token"] = OAUTH_TOKEN

    def refused(http, token):  # noqa: ANN001
        """GitHub's answer to a revoked token."""
        request = httpx.Request("GET", "https://api.github.com/user")
        raise httpx.HTTPStatusError("401", request=request, response=httpx.Response(401, request=request))

    opening_module = step_module("step.opening")
    monkeypatch.setattr(opening_module, "identity", refused)
    files = opening_module.before(world.ctx)
    assert ".config/gh/hosts.yml" not in files["executor"] and ".config/gh/hosts.yml" not in files["triage"]
