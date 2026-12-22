"""The shipped external plugin loads from its manifest alone, as the image ships it."""

import shutil
import time
from pathlib import Path

import pytest

from ge_core.run_plugins import plugin


def test_the_card_loads_from_its_manifest_alone(tmp_path):
    """The hosted image holds an external plugin's `plugin.toml` and nothing else."""
    source = Path(__file__).resolve().parents[1]
    (tmp_path / "open-code-review").mkdir()
    shutil.copy(source / "plugin.toml", tmp_path / "open-code-review")

    found = plugin("open-code-review", tmp_path)

    assert found.manifest.external is True
    assert found.role_names == ("reviewer",)
    assert found.manifest.roles[0].harnesses == (
        "codex",
        "claude-code",
        "antigravity-cli",
        "opencode",
        "pi",
    )


REPO = Path(__file__).resolve().parents[4]
PLUGINS = REPO / "packages" / "plugins"


def _review_tool():  # noqa: ANN202
    """The code-review tool's runner registry module, imported from its own source folder."""
    import sys

    sys.path.insert(0, str(PLUGINS / "code-review" / "src"))
    from review_core.launcher import runners

    return runners


def _agent_cli():  # noqa: ANN202
    """This plugin's command builder, loaded from its file as the workflow runs it."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("agent_cli", PLUGINS / "open-code-review/agent_cli.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_cli_a_review_card_offers_has_a_runner_row_and_a_session_command():
    """A CLI added to either card without its rows would fail every review that picks it."""
    import tomllib

    runners, agent_cli = _review_tool(), _agent_cli()
    registry = runners.load_registry()
    pins = tomllib.loads((REPO / "packages/ge-core/src/ge_core/pinned_clis.toml").read_text())
    # A pinned row is named for its binary; `harbor_agent` is the name a card's pick carries.
    runs = [row.get("run", {}) for row in pins["cli"]]
    takes_a_key = {run.get("harbor_agent") for run in runs if "api_key_env" in run}
    # A CLI that only an external runner installs (OpenCode, Pi) takes a key and no sign-in.
    no_sign_in = {run.get("harbor_agent") for run in runs if run.get("external_only")}
    assert not no_sign_in & set(plugin("code-review", PLUGINS).manifest.roles[0].harnesses)
    for name in ("code-review", "open-code-review"):
        for harness in plugin(name, PLUGINS).manifest.roles[0].harnesses:
            kinds = [] if harness in no_sign_in else ["sign_in"]
            for kind in (*kinds, *(["api_key"] if harness in takes_a_key else [])):
                row = runners.row_for(registry, harness, kind)
                # The platform's own switch keeps each CLI at the version the row installs.
                assert row.install and pins["update_off"][harness].items() <= row.env.items()
            for name_, value in pins["update_off"][harness].items():
                assert f"{name_}={value} " in agent_cli.command(harness, "high")
            assert "{model}" in agent_cli.command(harness, "high")
    table = tomllib.loads((PLUGINS / "open-code-review/agent-cli.toml").read_text())
    assert set(table) == set(plugin("open-code-review", PLUGINS).manifest.roles[0].harnesses)


def test_the_cards_effort_reaches_the_session_command_as_one_shell_word(tmp_path):
    """Open Code Review runs the command in a shell, so the effort is quoted; none means high."""
    agent_cli = _agent_cli()

    assert "--effort medium --prompt={prompt}" in agent_cli.command("antigravity-cli", "medium")
    assert "model_reasoning_effort='x; rm' {prompt}" in agent_cli.command("codex", "x; rm")
    assert "--effort high -- {prompt}" in agent_cli.command("claude-code", None)
    facts = tmp_path / "order.json"
    facts.write_text('{"harness": "codex", "effort": "xhigh"}')
    assert agent_cli.main([str(facts)]) == 0


def test_each_session_command_names_the_traces_the_platform_pins_for_its_cli():
    """keep-traces.sh copies the files each row's `traces` names, which are pinned_clis.toml's."""
    import tomllib

    pins = tomllib.loads((REPO / "packages/ge-core/src/ge_core/pinned_clis.toml").read_text())
    runs = [row.get("run", {}) for row in pins["cli"]]
    pinned = {run["harbor_agent"]: run.get("traces") for run in runs if "harbor_agent" in run}
    table = tomllib.loads((PLUGINS / "open-code-review/agent-cli.toml").read_text())

    assert {name: row["traces"] for name, row in table.items()} == {name: pinned[name] for name in table}


def test_the_antigravity_row_installs_the_release_the_platform_pins():
    """The review tool carries its own copy of the pin, so it must name the platform's."""
    import tomllib

    pins = tomllib.loads((REPO / "packages/ge-core/src/ge_core/pinned_clis.toml").read_text())
    (agy,) = [r for r in pins["cli"] if r.get("run", {}).get("harbor_agent") == "antigravity-cli"]
    install = _review_tool().load_registry()["agy-ci"].install

    for artifact in agy["artifacts"].values():
        asset = artifact["url"].rsplit("/", 1)[-1].removesuffix(".tar.gz")
        assert f"/download/{agy['version']}/$asset.tar.gz" in install and f"asset={asset} " in install
        assert artifact["digest"].removeprefix("sha256:") in install


def test_the_npm_rows_install_the_release_the_platform_pins():
    """The app's images never hold these two, so the runner row is what installs the pinned version."""
    import tomllib

    pins = tomllib.loads((REPO / "packages/ge-core/src/ge_core/pinned_clis.toml").read_text())
    registry = _review_tool().load_registry()
    packages = {"opencode": "opencode-ai", "pi": "@earendil-works/pi-coding-agent"}
    rows = {row["name"]: row for row in pins["cli"] if row.get("run", {}).get("external_only")}

    assert set(rows) == set(packages)
    for name, row in rows.items():
        assert registry[f"{name}-ci"].install == f"npm install -g {packages[name]}@{row['version']}"
        # Nothing runs the runner row's own arguments, so only this keeps them the pinned ones.
        argv, at = row["run"]["argv"], row["run"]["argv"].index("{effort_args}")
        pinned = [name, *argv[:at], *row["run"]["effort"], *argv[at + 1 :]]
        assert list(registry[f"{name}-ci"].argv) == pinned


def test_opencode_sessions_share_no_database_and_print_their_trace():
    """Eight first sessions on one HOME lost six to its locked database (2026-12-22), and a session
    whose database is in memory leaves only what it prints."""
    command = _agent_cli().command("opencode", "xhigh")

    assert "OPENCODE_DB=:memory: " in command and "--variant xhigh -- {prompt}" in command
    assert command.startswith("set -o pipefail; ") and '| tee "$HOME/.opencode-sessions/' in command


def test_a_row_with_no_session_reader_installs_its_cli_and_cannot_start_a_review():
    """The code review team reads each CLI's own record; it has no reader for these two."""
    runners = _review_tool()
    registry = runners.load_registry()

    for name in ("opencode-ci", "pi-ci"):
        assert registry[name].install
        for reader in ("parser", "activity"):
            with pytest.raises(runners.RegistryError, match="no session reader"):
                getattr(registry[name], reader)


def test_the_workflow_reads_the_card_and_no_repository_variable():
    """The card is the only switch and the only source of the model, effort and credential."""
    import yaml

    text = (REPO / ".github/workflows/open-code-review.yml").read_text()
    job = yaml.safe_load(text)["jobs"]["review"]
    card, _, review, report, *_ = job["steps"][1:]
    script = (REPO / "packages/plugins/open-code-review/read-card.sh").read_text()

    assert "vars." not in text and "CODEX_AUTH_JSON_B64" not in text
    # The job holds an admin's SE key, so it runs for exactly the pull requests code-review does.
    guarded = yaml.safe_load((REPO / ".github/workflows/code-review.yml").read_text())
    assert " ".join(job["if"].split()) == " ".join(guarded["jobs"]["review"]["if"].split())
    assert card["env"]["SE_API_KEY"] == "${{ secrets.SE_API_KEY }}"
    assert 'bash "$tool/open-code-review/read-card.sh" "$tool"' in card["run"]
    assert "--plugin open-code-review" in script and "agent_cli.py" in script
    assert review["if"] == "steps.card.outputs.off != 'true'"
    # A review step that failed is when the report has the most to name.
    assert report["if"] == (
        "${{ !cancelled() && steps.card.outcome == 'success' && steps.card.outputs.off != 'true' }}"
    )
    assert review["with"]["llm_model"] == "${{ steps.card.outputs.model }}"
    assert review["with"]["review_concurrency"] == "${{ steps.card.outputs.concurrency }}"
    # Without it a file's failure reaches the log only as "provider or subtask request failed".
    assert review["with"]["stream_progress"] == "true"
    assert "report-unreviewed.sh" in report["run"]


def test_the_shared_action_runs_the_workflows_steps():
    """Other repositories run action.yml; it reads the same card with the same scripts and runs
    the same pinned reviewer with the same settings as this repository's workflow."""
    import yaml

    job = yaml.safe_load((REPO / ".github/workflows/open-code-review.yml").read_text())
    _, card, sandbox, review, report, keep, upload = job["jobs"]["review"]["steps"]
    action = yaml.safe_load((PLUGINS / "open-code-review/action.yml").read_text())
    shared_card, shared_sandbox, shared_review, shared_report, shared_keep, shared_upload = action["runs"]["steps"]

    assert action["runs"]["using"] == "composite"
    assert shared_card["id"] == "card"
    assert shared_card["env"]["SE_API_KEY"] == "${{ inputs.se-api-key }}"
    assert 'bash "$tool/open-code-review/read-card.sh" "$tool"' in shared_card["run"]
    assert shared_sandbox["run"] == sandbox["run"]
    assert shared_review["uses"] == review["uses"]
    assert {k: v for k, v in shared_review["with"].items() if k != "github_token"} == {
        k: v for k, v in review["with"].items() if k != "github_token"
    }
    assert shared_review["with"]["github_token"] == "${{ inputs.github-token }}"
    assert shared_report["run"] == report["run"] and shared_report["if"] == report["if"]
    for step in (shared_sandbox, shared_review):
        assert step["if"] == "steps.card.outputs.off != 'true'"
    assert shared_keep["run"] == keep["run"] and shared_upload == upload
    assert keep["id"] == shared_keep["id"] == "keep"
    # The job's GitHub token is blanked in the traces too.
    assert keep["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}
    assert shared_keep["env"] == {"GITHUB_TOKEN": "${{ inputs.github-token }}"}
    # The traces matter most when the job is cancelled at its time limit, so they run then too;
    # the upload only once the keep step emptied the folder and blanked what it copied in.
    assert keep["if"] == shared_keep["if"]
    assert keep["if"].startswith("${{ always() && steps.card.outcome == 'success'")
    assert upload["if"] == "${{ always() && steps.keep.outcome == 'success' }}"
    # Each kept file sits under its CLI's dot folder, such as `.claude/projects`.
    assert upload["with"]["include-hidden-files"] is True
    assert upload["with"]["path"] == "${{ runner.temp }}/open-code-review-traces"
    assert keep["run"].endswith('"$RUNNER_TEMP/open-code-review-traces"')
    # Traces can hold the PR's diff and anyone with read access downloads them: keep them as long
    # as ci.yml keeps its own artifacts, not for the repository's default.
    ci = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())
    kept_days = {
        step["with"]["retention-days"]
        for ci_job in ci["jobs"].values()
        for step in ci_job["steps"]
        if "upload-artifact" in step.get("uses", "")
    }
    assert len(kept_days) == 1 and upload["with"]["retention-days"] == kept_days.pop()


def _report(result_path: Path) -> str:
    """What report-unreviewed.sh prints for one review result file."""
    import subprocess

    script = REPO / "packages/plugins/open-code-review/report-unreviewed.sh"
    done = subprocess.run(["bash", str(script), str(result_path)], capture_output=True, text=True, check=True)
    return done.stdout


def test_a_partial_review_names_each_unreviewed_file_and_warns(tmp_path):
    """A partial result names each failed file with its class and reason, and warns on the run."""
    import json

    result = tmp_path / "ocr-result.json"
    failed = [
        {
            "path": "services/api/schemas.py",
            "classification": "provider",
            "reason": "provider or subtask request failed",
        },
        # A path is pull-request text; on its own line it must not start a workflow command.
        {"path": "a\n::error::x", "classification": "provider", "reason": "r"},
    ]
    result.write_text(
        json.dumps(
            {
                "status": "partial",
                "message": "Review partially complete: 2 finding(s); 12 of 27 selected item(s) failed.",
                "manifest": {"coverage": {"failed": failed}},
            }
        )
    )

    lines = _report(result).splitlines()

    assert lines[0] == ('unreviewed: "services/api/schemas.py" (provider: "provider or subtask request failed")')
    assert lines[1].startswith('unreviewed: "a\\n::error::x"')
    assert lines[2] == (
        "::warning title=Open Code Review::Review partially complete: 2 finding(s); 12 of 27 selected item(s) failed."
    )
    assert not any(line.startswith("::error") for line in lines)


def test_a_complete_review_reports_nothing_and_a_missing_result_warns(tmp_path):
    """A complete review prints nothing; no result file is a warning, not a failed step."""
    import json

    result = tmp_path / "ocr-result.json"
    result.write_text(
        json.dumps(
            {
                "status": "complete",
                "message": "Review complete: 0 finding(s) across 1 selected item(s).",
                "manifest": {"coverage": {"failed": []}},
            }
        )
    )

    assert _report(result) == ""
    assert _report(tmp_path / "missing.json").startswith(
        "::warning title=Open Code Review::no readable review result at "
    )


@pytest.mark.parametrize(
    "result",
    [
        [],
        {},
        {"manifest": None},
        {"manifest": [1]},
        {"manifest": {"coverage": {"failed": ["x"]}}},
        {"status": "complete"},
        {"status": "complete", "manifest": {"coverage": {"failed": None}}},
    ],
)
def test_a_result_of_any_shape_ends_in_a_warning_and_never_a_traceback(tmp_path, result):
    """The step exists to flag an odd review, so an odd result file is a warning, not a failure."""
    import json

    path = tmp_path / "ocr-result.json"
    path.write_text(json.dumps(result))

    warning = _report(path).splitlines()[-1]

    assert warning.startswith("::warning title=Open Code Review::") and "None" not in warning


def test_a_classification_prints_only_as_a_plain_word(tmp_path):
    """A malformed result's classification is printed too, so it must not carry a line break."""
    import json

    failed = [{"path": "a", "classification": "x\n::error::y", "reason": "r"}]
    path = tmp_path / "ocr-result.json"
    path.write_text(json.dumps({"status": "partial", "manifest": {"coverage": {"failed": failed}}}))

    lines = _report(path).splitlines()

    assert lines[0] == 'unreviewed: "a" (unclassified: "r")'
    assert not any(line.startswith("::error") for line in lines)


def test_the_card_step_reads_the_scripts_of_the_revision_it_runs_from():
    """A pull_request run takes its workflow from the merge commit; a branch made before
    read-card.sh existed has no copy at its head, so the scripts come from that commit too."""
    import yaml

    job = yaml.safe_load((REPO / ".github/workflows/open-code-review.yml").read_text())["jobs"]["review"]

    assert job["steps"][0]["with"]["ref"] == (
        "${{ startsWith(github.event.pull_request.head.ref, 'bot/')"
        " && github.event.repository.default_branch || github.sha }}"
    )


@pytest.mark.parametrize("command", ["raise SystemExit(1)", "pass"])
def test_the_card_step_fails_when_it_cannot_build_the_session_command(tmp_path, command):
    """A card that yields no session command fails its own step, before the job gets the pick."""
    import os
    import subprocess

    tool = tmp_path / "tool"
    order = tool / "code-review/src/review_core/ci"
    order.mkdir(parents=True)
    for package in (order.parent, order):
        (package / "__init__.py").touch()
    (order / "order.py").write_text(
        "import argparse, json\n"
        "p = argparse.ArgumentParser()\n"
        "for flag in ('--api-url', '--plugin', '--home', '--env-file', '--out', '--repo', '--pr'):\n"
        "    p.add_argument(flag)\n"
        "a = p.parse_args()\n"
        "open(a.env_file, 'w').write('ANTHROPIC_MODEL=m\\n')\n"
        "json.dump({'status': 'ok', 'model': 'm'}, open(a.out, 'w'))\n"
    )
    (tool / "open-code-review").mkdir()
    (tool / "open-code-review/agent_cli.py").write_text(command + "\n")
    output, job_env, temp = tmp_path / "output", tmp_path / "env", tmp_path / "temp"
    output.touch()
    job_env.touch()
    temp.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "RUNNER_TEMP": str(temp)}
    env |= {"GITHUB_OUTPUT": str(output), "GITHUB_ENV": str(job_env), "GITHUB_REPOSITORY": "o/r"}
    env |= {"CR_API_URL": "http://127.0.0.1:9", "CR_PR": "7"}

    done = subprocess.run(
        ["bash", str(REPO / "packages/plugins/open-code-review/read-card.sh"), str(tool)],
        env=env,
        capture_output=True,
        text=True,
    )

    assert done.returncode != 0
    assert job_env.read_text() == "" and output.read_text() == ""


_ON = {
    "harness": "claude-code",
    "model": "claude-haiku-5-5",
    "effort": "xhigh",
    "credential": "api_key",
    "env": {"ANTHROPIC_BASE_URL": "https://gateway.example/v1", "ANTHROPIC_MODEL": "claude-haiku-5-5"},
    "files": {},
    "key_env": "ANTHROPIC_API_KEY",
}
_SIGN_IN = {
    "harness": "codex",
    "model": "gpt-6-luna",
    "effort": "high",
    "credential": "sign_in",
    "env": {},
    "files": {".codex/auth.json": '{"tokens": {"refresh_token": "rt_' + "w" * 40 + '"}}'},
    "key_env": None,
}
_OPENCODE = {
    "harness": "opencode",
    "model": "gpt-6-luna",
    "effort": "xhigh",
    "credential": "api_key",
    "env": {},
    "files": {".config/opencode/opencode.json": "{}"},
    "key_env": "OPENAI_API_KEY",
}


@pytest.mark.parametrize("caller", ["workflow", "action"])
@pytest.mark.parametrize("pick", ["api_key", "sign_in", "opencode", "off"])
def test_each_card_step_runs_as_written_against_a_stub_platform(tmp_path, caller, pick):
    """The workflow's and action.yml's `Read the card` runs, taken from their YAML: an on card
    readies the review step and saves a sign-in's login as written; an Off card writes `off=true`."""
    import http.server
    import json
    import os
    import subprocess
    import threading

    import yaml

    asked = []

    class Platform(http.server.BaseHTTPRequestHandler):
        """The order route: the pick, or the 409 for a card switched off."""

        def do_POST(self):  # noqa: N802
            """Answer one order and keep what was asked."""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            asked.append((self.path, self.headers["Authorization"], body))
            off = {"detail": {"code": "off", "message": "an admin has switched this plugin off"}}
            data = json.dumps({"api_key": _ON, "sign_in": _SIGN_IN, "opencode": _OPENCODE}.get(pick, off)).encode()
            self.send_response(409 if pick == "off" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            """Keep the test's output to its failures."""

    server = http.server.HTTPServer(("127.0.0.1", 0), Platform)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    workspace, temp, home, bin_ = (tmp_path / name for name in ("ws", "temp", "home", "bin"))
    for folder in (workspace, temp, home, bin_):
        folder.mkdir()
    (bin_ / "npm").write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path / "npm.log"}"\n')
    (bin_ / "npm").chmod(0o755)
    output, job_env = tmp_path / "output", tmp_path / "env"
    output.touch()
    job_env.touch()
    env = {
        "PATH": f"{bin_}:{os.environ['PATH']}",
        "HOME": str(home),
        "RUNNER_TEMP": str(temp),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_ENV": str(job_env),
        "GITHUB_REPOSITORY": "davidbzyk/example",
        "SE_API_KEY": "ge-sk-test.secret",
        "CR_API_URL": f"http://127.0.0.1:{server.server_port}/api/ge",
        "CR_PR": "7",
    }
    if caller == "workflow":
        card = yaml.safe_load((REPO / ".github/workflows/open-code-review.yml").read_text())
        card = card["jobs"]["review"]["steps"][1]
        # The sparse checkout's layout, with only the parts the step reads.
        for part in ("code-review/src", "open-code-review"):
            shutil.copytree(PLUGINS / part, workspace / ".review-tool/packages/plugins" / part)
    else:
        card = yaml.safe_load((PLUGINS / "open-code-review/action.yml").read_text())["runs"]["steps"][0]
        env["GITHUB_ACTION_PATH"] = str(PLUGINS / "open-code-review")
    try:
        done = subprocess.run(
            ["bash", "-e", "-c", card["run"]], cwd=workspace, env=env, capture_output=True, text=True, timeout=120
        )
    finally:
        server.shutdown()

    assert done.returncode == 0, done.stderr
    assert set(card["env"]) == {"SE_API_KEY", "CR_API_URL", "CR_PR"}
    assert asked == [
        (
            "/api/ge/settings/plugins/open-code-review/order",
            "Bearer ge-sk-test.secret",
            {"repository": "davidbzyk/example", "pull_request": "7"},
        )
    ]
    variables = dict(line.split("=", 1) for line in job_env.read_text().splitlines())
    if pick == "sign_in":
        # Saved before the session, so keep-traces.sh blanks it even after the CLI refreshes it.
        saved = temp / "open-code-review-order/logins/.codex/auth.json"
        assert saved.read_text() == _SIGN_IN["files"][".codex/auth.json"]
        assert saved.stat().st_mode & 0o077 == 0
        assert output.read_text() == "model=gpt-6-luna\n"
    elif pick == "opencode":
        # Eight of its sessions at once ran out of memory; the others keep the tool's own eight.
        assert output.read_text() == "model=gpt-6-luna\nconcurrency=4\n"
        assert variables["OPENAI_API_KEY"] == "ge-sk-test.secret"
        assert (home / ".config/opencode/opencode.json").read_text() == "{}"
        assert "opencode-ai@" in (tmp_path / "npm.log").read_text()
    elif pick == "api_key":
        assert output.read_text() == "model=claude-haiku-5-5\n"
        assert variables["ANTHROPIC_API_KEY"] == "ge-sk-test.secret"
        assert variables["ANTHROPIC_BASE_URL"] == _ON["env"]["ANTHROPIC_BASE_URL"]
        assert "xhigh" in variables["OCR_AGENT_CLI_COMMAND"]
        assert "claude-code" in (tmp_path / "npm.log").read_text()
        assert (temp / "review-tool/open-code-review/report-unreviewed.sh").is_file()
        # Names only: keep-traces.sh reads the values from the job's environment.
        names = (temp / "open-code-review-order/env-names").read_text().split()
        assert sorted(names) == sorted([*_ON["env"], "ANTHROPIC_API_KEY"])
        assert "ge-sk-test.secret" not in (temp / "open-code-review-order/env-names").read_text()
    else:
        assert output.read_text() == "off=true\n"
        assert variables == {} and not (tmp_path / "npm.log").exists()
    assert not (workspace / ".review-tool").exists()


def _keep_traces(tmp_path: Path, order: dict, env: dict[str, str], inherited=None, tool=True, during=None):  # noqa: ANN001, ANN202
    """keep-traces.sh as the job runs it: `--logins` in read-card.sh, which wrote `order` and `env`'s
    names, then `during()` as the session, then the copy: (completed process, the folder it fills)."""
    import json
    import os
    import subprocess

    temp, home = tmp_path / "temp", tmp_path / "home"
    if tool:
        (temp / "review-tool/code-review").mkdir(parents=True)
        (temp / "review-tool/code-review/src").symlink_to(PLUGINS / "code-review/src")
    folder = temp / "open-code-review-order"
    folder.mkdir(parents=True)
    (folder / "order.json").write_text(json.dumps({"status": "ok", **order}))
    (folder / "env-names").write_text("".join(f"{name}\n" for name in env))
    out = temp / "open-code-review-traces"
    job_env = {"PATH": os.environ["PATH"], "HOME": str(home), "RUNNER_TEMP": str(temp), **env, **(inherited or {})}
    script = str(REPO / "packages/plugins/open-code-review/keep-traces.sh")
    saved = subprocess.run(["bash", script, "--logins"], env=job_env, capture_output=True, text=True)
    assert saved.returncode == 0, saved.stderr
    if during:
        during()
    done = subprocess.run(["bash", script, str(out)], env=job_env, capture_output=True, text=True)
    done.logins = saved  # the `--logins` run's own process
    return done, out


def test_an_api_key_pick_keeps_its_turns_and_model_with_its_credentials_blanked(tmp_path):
    """Claude Code's and agy's traces are copied with every credential blanked and the model and
    token counts kept; a file left in the folder, a linked folder and an unreadable file are not."""
    import json
    import os

    key, token, runtime = "ge-sk-" + "k" * 30, "ghs_" + "t" * 36, "rt." + "x" * 40
    short = "hunter2-ab"  # 10 characters: under the login files' 16-character floor
    model = "claude-haiku-5-5"  # 16 characters: as long as the shortest credential
    home = tmp_path / "home"
    claude = home / ".claude/projects/-ws"
    claude.mkdir(parents=True)
    usage = {"input_tokens": 1200, "output_tokens": 340}
    tool = f"env: {key} {token} {runtime} {short}"
    turn = {"message": {"model": model, "usage": usage}, "tool": tool}
    (claude / "s1.jsonl").write_text(json.dumps(turn) + "\n")
    (claude / "locked.jsonl").write_text(key)
    (claude / "locked.jsonl").chmod(0)
    brain = home / ".gemini/antigravity-cli/brain/c1"
    brain.mkdir(parents=True)
    (brain / "transcript_full.jsonl").write_text(json.dumps({"out": key}))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "other.jsonl").write_text("{}\n")
    (home / ".opencodereview").mkdir()
    (home / ".opencodereview/sessions").symlink_to(elsewhere)
    left = tmp_path / "temp/open-code-review-traces/claude-code/left.jsonl"  # by the session
    left.parent.mkdir(parents=True)
    left.write_text(key)
    env = {"ANTHROPIC_API_KEY": key, "ANTHROPIC_MODEL": model, "GITHUB_TOKEN": token}
    inherited = {"ACTIONS_RUNTIME_TOKEN": runtime, "DEPLOY_PASSWORD": short}

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, env, inherited)

    assert done.returncode == 0, done.stderr
    kept = (out / "claude-code/.claude/projects/-ws/s1.jsonl").read_text()
    assert key not in kept and token not in kept and runtime not in kept and short not in kept
    assert json.loads(kept)["message"] == {"model": model, "usage": usage}
    agy = out / "antigravity-cli/.gemini/antigravity-cli/brain/c1/transcript_full.jsonl"
    assert key not in agy.read_text()
    assert not (out / "open-code-review").exists() and not left.exists()
    if os.geteuid() != 0:  # root reads a file whatever its mode
        assert not (out / "claude-code/.claude/projects/-ws/locked.jsonl").exists()
        assert "claude-code file .claude/projects/-ws/locked.jsonl not kept: PermissionError" in done.stdout
        assert "traces kept: claude-code 1 file(s), antigravity-cli 1 file(s)" in done.stdout
    # A file under a linked folder is named, so a partly missing trace set is not silent.
    assert "open-code-review file .opencodereview/sessions/other.jsonl not kept: reached through a link" in done.stdout


def test_the_forks_own_session_is_kept_with_a_credential_blanked_in_every_form_the_poster_checks(tmp_path):
    """OCR's own session is copied with a credential blanked also reversed, in hex and in base64 at
    any offset, as `encodings` gives them; a git header base64-encodes the job token past a prefix."""
    import base64
    import json
    import re

    key, token = "ge-sk-" + "a1B2c3D4" * 4, "ghs_" + "Zy9Xw8Vu" * 4 + "abcd"
    header = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    printed = {
        "reversed": key[::-1],
        "hex": key.encode().hex(),
        "base64": base64.b64encode(key.encode()).decode(),
        "urlsafe": base64.urlsafe_b64encode(b"!" + key.encode()).decode(),
        "git": f"AUTHORIZATION: basic {header}",
    }
    sessions = tmp_path / "home/.opencodereview/sessions"
    sessions.mkdir(parents=True)
    (sessions / "s1.jsonl").write_text(json.dumps(printed) + "\n")
    env = {"ANTHROPIC_API_KEY": key, "GITHUB_TOKEN": token}

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, env)

    assert done.returncode == 0, done.stderr
    kept = json.loads((out / "open-code-review/.opencodereview/sessions/s1.jsonl").read_text())
    blank = re.escape("[credential removed]")
    assert kept["reversed"] == kept["hex"] == "[credential removed]"
    # Only the characters a neighbouring byte shares with the secret, at most four a side, are left.
    assert re.fullmatch(rf"{blank}\S{{0,4}}", kept["base64"])
    assert re.fullmatch(rf"\S{{4}}{blank}\S{{0,4}}", kept["urlsafe"])
    assert re.fullmatch(rf"AUTHORIZATION: basic {re.escape(header[:20])}{blank}\S{{0,4}}", kept["git"])
    assert "traces kept: open-code-review 1 file(s)" in done.stdout


def test_a_sign_in_is_blanked_as_written_and_as_refreshed_also_in_its_json_form(tmp_path):
    """A sign-in's login as written and as its CLI refreshed it, its variables and their JSONL-escaped
    forms are blanked; a link to the login, also one left at the folder, is not followed."""
    import json

    written = 'rt_"' + "r" * 20 + "\\" + "r" * 20
    refreshed = "rt_" + "f" * 40
    home = tmp_path / "home"
    login = home / ".codex/auth.json"
    (home / ".codex/sessions/2026").mkdir(parents=True)
    login.write_text(json.dumps({"tokens": {"refresh_token": written}}))
    rollout = home / ".codex/sessions/2026/rollout.jsonl"
    account = "chatgpt-account-0042"  # a sign-in variable whose name says nothing of a secret
    turn = {"cmd": f"cat auth.json -> {written}", "env": account, "later": refreshed}
    rollout.write_text(json.dumps(turn) + "\n")
    (home / ".codex/sessions/2026/login.jsonl").symlink_to(login)
    (tmp_path / "temp").mkdir()
    (tmp_path / "temp/open-code-review-traces").symlink_to(home / ".codex")
    order = {"credential": "sign_in", "files": [".codex/auth.json"]}

    def refresh():
        """The session's CLI swaps its login for a new one."""
        login.write_text(json.dumps({"tokens": {"refresh_token": refreshed}}))

    done, out = _keep_traces(tmp_path, order, {"CHATGPT_ACCOUNT": account}, during=refresh)

    assert done.returncode == 0, done.stderr
    kept = (out / "codex/.codex/sessions/2026/rollout.jsonl").read_text()
    assert written not in kept and json.dumps(written)[1:-1] not in kept
    assert json.loads(kept) == {
        "cmd": "cat auth.json -> [credential removed]",
        "env": "[credential removed]",
        "later": "[credential removed]",
    }
    assert not (out / "codex/.codex/sessions/2026/login.jsonl").exists()
    assert login.is_file() and not out.is_symlink()


def test_no_trace_is_kept_when_a_login_cannot_be_checked_against(tmp_path):
    """A login the order wrote but the step cannot read means the traces go unchecked, so none
    is kept; the step warns and the job goes on."""
    session = tmp_path / "home/.claude/projects/-ws/s1.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("{}\n")
    order = {"credential": "sign_in", "files": [".codex/auth.json"]}

    done, out = _keep_traces(tmp_path, order, {"ANTHROPIC_API_KEY": "x" * 20})

    assert done.returncode == 0, done.stderr
    assert not out.exists()
    assert "::warning title=Open Code Review traces::no traces kept" in done.stdout


def test_a_credential_named_by_a_short_variable_is_blanked_in_every_base64_form(tmp_path):
    """A variable named as a credential is blanked at any length: an 8-character value also where a
    transcript holds it base64-encoded at each of the three byte offsets, in both alphabets."""
    import base64
    import json

    # Its base64 holds `+` and `/`, so each alphabet gives its own run. Binary neighbours keep a
    # run from decoding to text, so only the secret's own base64 forms can blank it.
    short = "~~~?~~>?"
    raw = short.encode()
    windows = [(0, 8), (4, 12), (4, 12)]
    alphabets = (base64.b64encode, base64.urlsafe_b64encode)
    printed = [encode(b"\xff" * k + raw + b"\xff").decode() for k in range(3) for encode in alphabets]
    runs = [text[slice(*windows[i // 2])] for i, text in enumerate(printed)]
    assert len(set(runs)) == 6
    sessions = tmp_path / "home/.opencodereview/sessions"
    sessions.mkdir(parents=True)
    (sessions / "s1.jsonl").write_text(json.dumps({"seen": printed}) + "\n")

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {}, {"DEPLOY_PASSWORD": short})

    assert done.returncode == 0, done.stderr
    kept = (out / "open-code-review/.opencodereview/sessions/s1.jsonl").read_text()
    # Eight characters of each run carry nothing but the secret, whatever its neighbours are.
    assert not [run for run in runs if run in kept]
    assert kept.count("[credential removed]") == 6


def test_a_short_credential_base64_encoded_with_its_neighbours_is_blanked(tmp_path):
    """A 4-character password in a `Basic` header gives no base64 run of its own, so the header's
    whole run goes; a run that decodes to text without a credential stays."""
    import base64
    import json

    header = "Authorization: Basic " + base64.b64encode(b"bot:1234").decode()
    other = base64.b64encode(b"hello world").decode()
    sessions = tmp_path / "home/.opencodereview/sessions"
    sessions.mkdir(parents=True)
    (sessions / "s1.jsonl").write_text(json.dumps({"seen": [header, other]}) + "\n")

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {}, {"DEPLOY_PASSWORD": "1234"})

    assert done.returncode == 0, done.stderr
    kept = (out / "open-code-review/.opencodereview/sessions/s1.jsonl").read_text()
    assert "Ym90OjEyMzQ" not in kept and "Basic [credential removed]" in kept
    assert other in kept


@pytest.mark.parametrize("value", ["q", "qz"])
def test_a_credential_under_three_bytes_is_blanked_in_its_own_base64(tmp_path, value):
    """One or two bytes give no base64 run at any offset, so the value's own base64, padding and
    all (`q` is `cQ==`), is blanked; it is shorter than any run the decode pass reads."""
    import base64
    import json

    whole = base64.b64encode(value.encode()).decode()
    sessions = tmp_path / "home/.opencodereview/sessions"
    sessions.mkdir(parents=True)
    (sessions / "s1.jsonl").write_text(json.dumps({"seen": f"token {whole} end"}) + "\n")

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {}, {"FEATURE_KEY": value})

    assert done.returncode == 0, done.stderr
    kept = (out / "open-code-review/.opencodereview/sessions/s1.jsonl").read_text()
    assert whole not in kept and "token [credential removed] end" in kept


def test_a_short_sign_in_variable_is_blanked_as_order_py_masks_it(tmp_path):
    """order.py masks every non-empty sign-in variable, so a 6-character value whose name says
    nothing of a secret is blanked too; a file the order lists need not hold it."""
    import json

    session = tmp_path / "home/.claude/projects/-ws/s1.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(json.dumps({"account": "zq9xw7", "model": "claude-haiku-5-5"}) + "\n")
    login = tmp_path / "home/.claude/.credentials.json"
    login.write_text(json.dumps({"token": "t" * 30}))
    order = {"credential": "sign_in", "files": [".claude/.credentials.json"]}

    done, out = _keep_traces(tmp_path, order, {"CLAUDE_ACCOUNT": "zq9xw7"})

    assert done.returncode == 0, done.stderr
    kept = json.loads((out / "claude-code/.claude/projects/-ws/s1.jsonl").read_text())
    assert kept == {"account": "[credential removed]", "model": "claude-haiku-5-5"}


def test_a_credential_printed_with_separators_leaves_its_file_out(tmp_path):
    """A file holding a credential spaced out, split by backslashes or marked is left out, as the
    poster refuses it, also when JSON writes the mark as an escape (`\\n`, Go's `\\u003c`, nested)."""
    import json

    key = "ge-sk-" + "a1B2c3D4" * 4
    claude = tmp_path / "home/.claude/projects/-ws"
    claude.mkdir(parents=True)
    (claude / "spaced.jsonl").write_text(json.dumps({"out": " ".join(key)}) + "\n")
    (claude / "split.jsonl").write_text("\\".join(key) + "\n")
    (claude / "marked.jsonl").write_text(json.dumps({"out": "/".join(key)}) + "\n")
    (claude / "lines.jsonl").write_text(json.dumps({"out": "\n".join(key)}) + "\n")
    (claude / "go.jsonl").write_text('{"out": "' + "\\u003c".join(key) + '"}\n')
    nested = json.dumps({"tool": json.dumps({"out": "\n".join(key)})})
    (claude / "nested.jsonl").write_text(nested + "\n")
    (claude / "clean.jsonl").write_text(json.dumps({"out": key}) + "\n")
    env = {"ANTHROPIC_API_KEY": key}

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, env)

    assert done.returncode == 0, done.stderr
    kept = out / "claude-code/.claude/projects/-ws"
    assert [p.name for p in kept.iterdir()] == ["clean.jsonl"]
    assert key not in (kept / "clean.jsonl").read_text()
    for name in ("spaced", "split", "marked", "lines", "go", "nested"):
        assert f"claude-code file .claude/projects/-ws/{name}.jsonl not kept: it holds a credential" in done.stdout
    assert "traces kept: claude-code 1 file(s)" in done.stdout


def test_a_spaced_credential_with_a_character_json_writes_as_a_surrogate_pair_is_left_out(tmp_path):
    """JSON writes 💖 as the pair `\\ud83d\\udc96`; read as one character, a 17-character key with
    14 letters and digits, below the bare check's floor, is still found spaced out."""
    import json

    key = "ge-sk-a1B2c3D4e5💖"
    session = tmp_path / "home/.claude/projects/-ws/s1.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(json.dumps({"out": " ".join(key)}) + "\n")

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {"ANTHROPIC_API_KEY": key})

    assert done.returncode == 0, done.stderr
    assert "claude-code file .claude/projects/-ws/s1.jsonl not kept: it holds a credential" in done.stdout
    assert not (out / "claude-code/.claude/projects/-ws/s1.jsonl").exists()


def test_a_credential_whole_only_midway_through_its_nested_escapes_is_left_out(tmp_path):
    """Twice encoded, a key with a literal `\\n` and an `é` is whole only after two readings: the
    third turns its `\\n` into a line break, so each level is checked."""
    import json

    key = "ge-sk-a1B2\\nc3D4é"
    session = tmp_path / "home/.claude/projects/-ws/s1.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(json.dumps({"tool": json.dumps({"out": key})}) + "\n")

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {"ANTHROPIC_API_KEY": key})

    assert done.returncode == 0, done.stderr
    assert "claude-code file .claude/projects/-ws/s1.jsonl not kept: it holds a credential" in done.stdout
    assert not (out / "claude-code/.claude/projects/-ws/s1.jsonl").exists()


def test_a_file_whose_escapes_nest_past_the_cap_is_left_out_quickly(tmp_path):
    """`\\u005cu005c...` reveals one escape per reading (20,000 levels, a gigabyte held), so past 16
    levels it is left out; a key with a `\\n` and an `é`, whole after 11 readings, is still found."""
    import json

    key = "ge-sk-a1B2\\nc3D4é"
    sessions = tmp_path / "home/.claude/projects/-ws"
    sessions.mkdir(parents=True)
    (sessions / "deep.jsonl").write_text(json.dumps({"out": "\\" + "u005c" * 20_000}) + "\n")
    nested = key
    for _ in range(11):
        nested = json.dumps({"out": nested})
    (sessions / "nested.jsonl").write_text(nested + "\n")

    started = time.monotonic()
    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {"ANTHROPIC_API_KEY": key})

    assert done.returncode == 0, done.stderr
    assert time.monotonic() - started < 30
    file = "claude-code file .claude/projects/-ws"
    assert f"{file}/deep.jsonl not kept: its JSON escapes nest over 16 levels" in done.stdout
    assert f"{file}/nested.jsonl not kept: it holds a credential" in done.stdout
    assert not (out / "claude-code/.claude/projects/-ws").exists()


def test_a_file_is_kept_at_16_escape_readings_and_left_out_at_17(tmp_path):
    """A line break encoded 16 times is kept and 17 times left out; a key spelled one character a
    line and encoded 16 times shows only on the 16th reading, which is still checked."""
    import json

    key = "ge-sk-a1B2c3D4e5F6"

    def encoded(text, times):
        """`text` JSON-encoded `times` times, each adding one level of escapes, as a trace line."""
        for _ in range(times):
            text = json.dumps(text)
        return text + "\n"

    sessions = tmp_path / "home/.claude/projects/-ws"
    sessions.mkdir(parents=True)
    (sessions / "sixteen.jsonl").write_text(encoded("a\nb", 16))
    (sessions / "seventeen.jsonl").write_text(encoded("a\nb", 17))
    (sessions / "key.jsonl").write_text(encoded("\n".join(key), 16))

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {"ANTHROPIC_API_KEY": key})

    assert done.returncode == 0, done.stderr
    file = "claude-code file .claude/projects/-ws"
    assert (out / "claude-code/.claude/projects/-ws/sixteen.jsonl").exists()
    assert f"{file}/seventeen.jsonl not kept: its JSON escapes nest over 16 levels" in done.stdout
    assert f"{file}/key.jsonl not kept: it holds a credential" in done.stdout


def test_a_non_ascii_credential_is_blanked_as_json_holds_it_and_as_go_escapes_it(tmp_path):
    """A JSONL line holds a credential with a non-ASCII letter as \\u00e9, and the fork's Go session
    writer escapes `&`, `<` and `>` as \\u0026, \\u003c and \\u003e; every one of these is blanked."""
    key = "ge-sk-é&<>" + "q" * 12
    printed = {
        "python": "ge-sk-\\u00e9&<>" + "q" * 12,
        "go": "ge-sk-é\\u0026\\u003c\\u003e" + "q" * 12,
        "raw": key,
    }
    sessions = tmp_path / "home/.opencodereview/sessions"
    sessions.mkdir(parents=True)
    lines = [f'{{"{name}": "{text}"}}' for name, text in printed.items()]
    (sessions / "s1.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {"ANTHROPIC_API_KEY": key})

    assert done.returncode == 0, done.stderr
    kept = (out / "open-code-review/.opencodereview/sessions/s1.jsonl").read_text(encoding="utf-8")
    assert kept.splitlines() == [f'{{"{name}": "[credential removed]"}}' for name in printed]


def test_the_step_warns_when_the_logins_could_not_be_saved_and_keeps_no_trace(tmp_path):
    """A login the order lists but the copy cannot read: `--logins` warns with its exit code and
    the job goes on; no trace is kept, since the later copy has no login to check against."""
    session = tmp_path / "home/.claude/projects/-ws/s1.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("{}\n")
    order = {"credential": "sign_in", "files": [".codex/auth.json"]}

    done, out = _keep_traces(tmp_path, order, {"ANTHROPIC_API_KEY": "x" * 20})

    assert done.logins.returncode == 0
    assert "::warning title=Open Code Review traces::the logins were not saved (exit 1)" in done.logins.stdout
    assert not out.exists()


def test_a_one_letter_value_blanks_its_matches_without_nesting_or_withholding_the_file(tmp_path):
    """A credential-named variable of one letter, `e`, blanks each `e` of the trace once: the
    replacement text is not blanked again, and the file is not withheld for holding an `e`."""
    session = tmp_path / "home/.claude/projects/-ws/s1.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("hello\n")

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {}, {"FEATURE_KEY": "e"})

    assert done.returncode == 0, done.stderr
    assert (out / "claude-code/.claude/projects/-ws/s1.jsonl").read_text() == "h[credential removed]llo\n"


def test_a_short_credential_spaced_out_is_not_a_reason_to_withhold_the_file(tmp_path):
    """The separator check is the poster's, for credentials from its 16-character floor; a 3-letter
    value, which matches by chance once spaces go, blanks as written and does not withhold the file."""
    session = tmp_path / "home/.claude/projects/-ws/s1.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("ab c and xyz\n")

    done, out = _keep_traces(tmp_path, {"credential": "api_key", "files": []}, {}, {"DEPLOY_PIN_KEY": "abc"})

    assert done.returncode == 0, done.stderr
    assert (out / "claude-code/.claude/projects/-ws/s1.jsonl").read_text() == "ab c and xyz\n"
    assert "not kept" not in done.stdout


def test_a_script_that_stops_short_still_leaves_the_job_green(tmp_path):
    """Without the order client to import, the script stops; the step warns and exits 0."""
    done, out = _keep_traces(tmp_path, {"files": []}, {}, tool=False)

    assert done.returncode == 0, done.stderr
    assert "keeping the traces stopped (exit 1)" in done.stdout
    assert not out.exists()
