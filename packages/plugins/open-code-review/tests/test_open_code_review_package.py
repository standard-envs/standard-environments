"""The shipped external plugin loads from its manifest alone, as the image ships it."""

import shutil
from pathlib import Path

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
    for name in ("code-review", "open-code-review"):
        for harness in plugin(name, PLUGINS).manifest.roles[0].harnesses:
            for kind in ("sign_in", *(["api_key"] if harness in takes_a_key else [])):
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


def test_the_workflow_reads_the_card_and_no_repository_variable():
    """The card is the only switch and the only source of the model, effort and credential."""
    import yaml

    text = (REPO / ".github/workflows/open-code-review.yml").read_text()
    job = yaml.safe_load(text)["jobs"]["review"]
    card, _, review, report = job["steps"][1:]
    script = (PLUGINS / "open-code-review/read-card.sh").read_text()

    assert "vars." not in text and "CODEX_AUTH_JSON_B64" not in text
    # The job holds an admin's SE key, so it runs for exactly the pull requests code-review does.
    guarded = yaml.safe_load((REPO / ".github/workflows/code-review.yml").read_text())
    assert " ".join(job["if"].split()) == " ".join(guarded["jobs"]["review"]["if"].split())
    assert card["env"]["SE_API_KEY"] == "${{ secrets.SE_API_KEY }}"
    assert 'bash "$tool/open-code-review/read-card.sh" "$tool"' in card["run"]
    assert "--plugin open-code-review" in script and "agent_cli.py" in script
    assert review["if"] == report["if"] == "steps.card.outputs.off != 'true'"
    assert review["with"]["llm_model"] == "${{ steps.card.outputs.model }}"
    # Without it a file's failure reaches the log only as "provider or subtask request failed".
    assert review["with"]["stream_progress"] == "true"
    assert "report-unreviewed.sh" in report["run"]


def test_the_shared_action_runs_the_workflows_steps():
    """Other repositories run action.yml; it reads the same card with the same scripts and runs
    the same pinned reviewer with the same settings as this repository's workflow."""
    import yaml

    job = yaml.safe_load((REPO / ".github/workflows/open-code-review.yml").read_text())
    _, card, sandbox, review, report = job["jobs"]["review"]["steps"]
    action = yaml.safe_load((PLUGINS / "open-code-review/action.yml").read_text())
    shared_card, shared_sandbox, shared_review, shared_report = action["runs"]["steps"]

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
    assert shared_report["run"] == report["run"]
    for step in (shared_sandbox, shared_review, shared_report):
        assert step["if"] == "steps.card.outputs.off != 'true'"


def _report(result_path: Path) -> str:
    """What report-unreviewed.sh prints for one review result file."""
    import subprocess

    script = PLUGINS / "open-code-review/report-unreviewed.sh"
    done = subprocess.run(["bash", str(script), str(result_path)], capture_output=True, text=True, check=True)
    return done.stdout


def test_a_partial_review_names_each_unreviewed_file_and_warns(tmp_path):
    """The shape PR 2208's review wrote on 2026-11-18: 12 of 27 files failed, job green."""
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
