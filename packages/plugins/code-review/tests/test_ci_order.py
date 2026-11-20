"""The order client lays out what the platform's order route answers, as PR 1809 shipped it."""

import base64
import io
import json
import stat
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from review_core.ci import order  # noqa: E402
from review_core.ci.github import CredentialInOutput, _check, _encodings, credentials  # noqa: E402
from review_core.launcher.runners import _from_env_file  # noqa: E402

KEY = "se_" + "k9Q2" * 12
ACCESS = "eyJ" + "a1B2" * 20
REFRESH = "rt_" + "Zx81" * 14
# `POST /settings/plugins/{name}/order` for a Codex sign-in: the login at the CLI's own path.
SIGN_IN = {
    "harness": "codex",
    "model": "gpt-6-luna",
    "effort": "xhigh",
    "credential": "sign_in",
    "env": {},
    "files": {
        ".codex/auth.json": json.dumps(
            {"auth_mode": "chatgpt", "tokens": {"access_token": ACCESS, "refresh_token": REFRESH}}
        )
    },
    "key_env": None,
}
# The same route for a saved API key: the gateway's address, and the variable for the SE key.
API_KEY = {
    "harness": "claude-code",
    "model": "claude-haiku-5-5",
    "effort": "low",
    "credential": "api_key",
    "env": {
        "ANTHROPIC_BASE_URL": "https://gateway.standardenvs.com/k/anthro_4_2_api/claude-haiku-5-5",
        "ANTHROPIC_MODEL": "claude-haiku-5-5",
    },
    "files": {},
    "key_env": "ANTHROPIC_API_KEY",
}


def _answers(body: dict):  # noqa: ANN202
    """A sender that records the request and answers 200 with `body`."""
    seen = []

    def send(request, timeout=None):  # noqa: ANN001, ANN202
        seen.append((request, timeout))
        return io.BytesIO(json.dumps(body).encode())

    return send, seen


def _refuses(status: int, detail):  # noqa: ANN001, ANN202
    """A sender that answers `status` with FastAPI's `{"detail": ...}` body."""

    def send(request, timeout=None):  # noqa: ANN001, ANN202
        body = io.BytesIO(json.dumps({"detail": detail}).encode())
        raise urllib.error.HTTPError(request.full_url, status, "refused", {}, body)

    return send


def _run(tmp_path: Path, monkeypatch, send, capsys) -> tuple[int, dict | None, str, str]:  # noqa: ANN001
    """Run the client against `send`; (exit code, facts written, stdout, stderr)."""
    monkeypatch.setenv(order.KEY_ENV, KEY)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(order.urllib.request, "urlopen", send)
    out = tmp_path / "order.json"
    code = order.main([
        "--api-url", "https://api.example/", "--plugin", "code-review", "--home",
        str(tmp_path / "home"), "--env-file", str(tmp_path / "run.env"), "--out", str(out),
        "--repo", "o/r", "--pr", "7",
    ])  # fmt: skip
    shown = capsys.readouterr()
    return code, json.loads(out.read_text()) if out.exists() else None, shown.out, shown.err


def test_the_order_is_asked_for_with_the_se_key_and_names_the_pull_request() -> None:
    """One POST to the card's order route, the key as a bearer token."""
    send, seen = _answers(API_KEY)

    assert order.ask("https://api.example/", "code-review", KEY, {"pull_request": "7"}, send)

    ((request, _),) = seen
    assert request.full_url == "https://api.example/settings/plugins/code-review/order"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == f"Bearer {KEY}"
    # urllib's default User-Agent is refused at the platform's edge, so the client names its own.
    assert request.get_header("User-agent") == "code-review-order/1"
    assert json.loads(request.data) == {"pull_request": "7"}


def test_a_sign_in_lands_at_the_clis_path_owner_only_and_is_masked(
    tmp_path: Path, monkeypatch, capsys
) -> None:  # noqa: ANN001
    """The login file is written under the run's home at 0600, and its tokens are masked."""
    code, facts, out, _ = _run(tmp_path, monkeypatch, _answers(SIGN_IN)[0], capsys)

    login = tmp_path / "home" / ".codex" / "auth.json"
    assert code == 0
    assert json.loads(login.read_text())["tokens"]["refresh_token"] == REFRESH
    assert stat.S_IMODE(login.stat().st_mode) == 0o600
    assert f"::add-mask::{ACCESS}" in out and f"::add-mask::{REFRESH}" in out
    assert facts == {
        "status": "ok", "harness": "codex", "model": "gpt-6-luna", "effort": "xhigh",
        "credential": "sign_in", "files": [".codex/auth.json"],
        "runner": "codex-ci", "install": "npm install -g @openai/codex@0.161.0",
    }  # fmt: skip
    assert ACCESS not in json.dumps(facts) and KEY not in out


def test_an_api_key_order_gives_the_cli_the_gateway_and_the_runners_own_key(
    tmp_path: Path, monkeypatch, capsys
) -> None:  # noqa: ANN001
    """The env file holds the gateway address and the SE key under the CLI's variable."""
    code, facts, out, _ = _run(tmp_path, monkeypatch, _answers(API_KEY)[0], capsys)

    env_file = tmp_path / "run.env"
    assert code == 0 and (facts["credential"], facts["runner"]) == ("api_key", "claude-ci")
    assert _from_env_file(env_file, "ANTHROPIC_API_KEY") == KEY
    assert _from_env_file(env_file, "ANTHROPIC_BASE_URL") == API_KEY["env"]["ANTHROPIC_BASE_URL"]
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    # The address is no secret: masking it would blank every log line that names the gateway.
    assert "::add-mask::" not in out


def test_a_card_switched_off_is_a_clean_skip(tmp_path: Path, monkeypatch, capsys) -> None:  # noqa: ANN001
    """Off exits 0 and says so, so the job posts no review and stays green."""
    refused = _refuses(409, {"code": "off", "message": "an admin has switched this plugin off"})

    code, facts, out, _ = _run(tmp_path, monkeypatch, refused, capsys)

    assert (code, facts) == (0, {"status": "off"})
    assert "switched off" in out


@pytest.mark.parametrize(
    ("status", "detail", "named"),
    [
        (409, {"code": "not_set_up", "message": "pick a CLI, model and credential"},
         "not_set_up"),
        (403, {"code": "not_yours", "message": "this plugin's credential is another admin's"},
         "not_yours"),
        (401, "Not authenticated", "http_401"),
    ],
)  # fmt: skip
def test_any_other_refusal_fails_the_job_with_the_platforms_reason(
    tmp_path: Path, monkeypatch, capsys, status: int, detail, named: str
) -> None:  # noqa: ANN001
    """A card not set up, another admin's card and an expired key each exit non-zero."""
    code, facts, _, err = _run(tmp_path, monkeypatch, _refuses(status, detail), capsys)

    assert code == 2 and facts is None
    assert named in err and KEY not in err


def test_the_request_gives_up_after_a_minute(monkeypatch) -> None:  # noqa: ANN001
    """The client's own opener carries the deadline; a test's sender is used as given."""
    send, seen = _answers(API_KEY)
    monkeypatch.setattr(order.urllib.request, "urlopen", send)

    order.ask("https://api.example/", "code-review", KEY, {})

    assert seen[0][1] == 60


def test_a_platform_that_cannot_be_reached_or_answers_oddly_is_a_named_refusal() -> None:
    """A network failure and a non-object error body each say what happened, with no traceback."""

    def down(request):  # noqa: ANN001, ANN202
        raise urllib.error.URLError("Name or service not known")

    def odd(request):  # noqa: ANN001, ANN202
        raise urllib.error.HTTPError(request.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"[]"))

    def stalled(request):  # noqa: ANN001, ANN202
        raise TimeoutError

    with pytest.raises(order.Refused, match="could not be reached") as unreachable:
        order.ask("https://api.example/", "code-review", KEY, {}, down)
    with pytest.raises(order.Refused, match="no answer within a minute") as slow:
        order.ask("https://api.example/", "code-review", KEY, {}, stalled)
    assert slow.value.code == "unreachable"
    with pytest.raises(order.Refused, match="Bad Gateway") as gateway:
        order.ask("https://api.example/", "code-review", KEY, {}, odd)

    assert (unreachable.value.code, gateway.value.code) == ("unreachable", "http_502")


def test_a_file_path_that_leaves_the_runs_home_is_refused(tmp_path: Path) -> None:
    """The runner writes server-named paths, so one outside its home writes nothing."""
    escaping = {**SIGN_IN, "files": {"../outside.json": "{}"}}

    with pytest.raises(order.Refused) as refused:
        order.lay_out(escaping, tmp_path / "home", tmp_path / "run.env", KEY)

    assert refused.value.code == "bad_path"
    assert not (tmp_path / "outside.json").exists()


def test_a_pick_no_runner_row_serves_fails_the_job_before_anything_is_written(
    tmp_path: Path, monkeypatch, capsys
) -> None:  # noqa: ANN001
    """A card set to a CLI the review tool cannot start says so; no login reaches the disk."""
    unknown = {**SIGN_IN, "harness": "some-new-cli"}

    code, facts, _, err = _run(tmp_path, monkeypatch, _answers(unknown)[0], capsys)

    assert code == 2 and facts is None
    assert "no single runner row for some-new-cli on a sign_in pick" in err
    assert not (tmp_path / "home").exists()


def test_a_sign_ins_token_is_refused_in_what_is_posted_wherever_the_order_put_it(
    tmp_path: Path,
) -> None:
    """Claude Code's token sits in the env file and Antigravity's in a file of its own; a
    review that quotes either, or a copy an agent's CLI rewrote, is not posted."""
    claude, rewritten = "sk-ant-oat01-" + "Ab12" * 12, "ya29." + "Zx81" * 12
    env_file, login = tmp_path / "run.env", tmp_path / "home" / "token"
    env_file.write_text(f"CLAUDE_CODE_OAUTH_TOKEN={claude}\n")
    login.parent.mkdir()
    login.write_text(json.dumps({"token": {"access_token": ACCESS, "refresh_token": REFRESH}}))
    copy = tmp_path / "runs" / "agents" / "security" / "home" / "token"
    copy.parent.mkdir(parents=True)
    copy.write_text(rewritten + "\n")  # not JSON: each line of a bare token file counts

    secrets = credentials([login, copy], [], [env_file])

    assert {claude, ACCESS, REFRESH, rewritten} <= set(secrets)
    for leaked in (claude, rewritten, REFRESH[::-1]):
        with pytest.raises(CredentialInOutput):
            _check([f"the reviewer printed {leaked}"], secrets)
    _check(["an ordinary finding about calc.py"], secrets)


def test_a_secret_under_the_floor_gets_its_base64_runs_when_a_caller_lowers_it() -> None:
    """The poster keeps base64 runs from 16 characters; a caller can lower that floor."""
    secret = "pw-8chrs"
    raw = secret.encode()

    assert _encodings(secret) == [secret, secret[::-1], raw.hex()]
    lowered = _encodings(secret, floor=1)
    # Each byte offset a transcript can hold it at gives eight characters only this secret makes.
    assert base64.b64encode(raw).decode()[:8] in lowered
    assert base64.b64encode(b"." + raw).decode()[4:12] in lowered
    assert base64.urlsafe_b64encode(b".." + raw).decode()[4:12] in lowered
