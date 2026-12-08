"""The plugin's manifest as the app loads it: two roles, the trusted step, the trigger and the report."""

from __future__ import annotations

import ast
from pathlib import PurePath

import pytest
from alert_triage import layout
from at_support import GRAPH, PLUGIN, plugin_root

from ge_core.pinned_clis import plugin_harnesses, plugin_harnesses_for
from ge_core.plugin_step import load_step
from ge_core.plugin_trigger import load_intake, load_refused
from ge_core.run_plugins import load_plugins, plugin, published_skill_files


@pytest.fixture(scope="module")
def found():
    """The alert-triage plugin as the repo's loader finds it."""
    return plugin("alert-triage", plugin_root())


def test_the_repos_plugins_all_load_with_this_one(found):
    """The repos plugins all load with this one."""
    assert "alert-triage" in [item.name for item in load_plugins(plugin_root())]


def test_triage_runs_a_langgraph_graph_and_the_executor_runs_claude_code(found):
    """Triage runs a langgraph graph, the executor runs claude code, and the reviewer
    serves triage as its fixer's review subagent (PR 1773)."""
    roles = {role.name: role for role in found.manifest.roles}
    assert found.role_names == ("triage", "executor", "reviewer")
    assert roles["reviewer"].serves == "triage" and roles["triage"].serves is None
    assert roles["triage"].harnesses == ("langgraph",)
    assert roles["executor"].harnesses == ("claude-code",)
    assert set(roles["triage"].harnesses) | set(roles["executor"].harnesses) <= set(plugin_harnesses())


def test_the_graph_project_is_offered_the_langgraph_harness(found):
    """The graph project is offered the langgraph harness."""
    assert "langgraph" in plugin_harnesses_for(published_skill_files(found))


def test_the_executor_runs_only_when_triage_wrote_its_prompt(found):
    """The executor runs only when triage wrote its prompt."""
    roles = {role.name: role for role in found.manifest.roles}
    assert roles["executor"].prompt_file == layout.EXECUTOR_PROMPT
    assert roles["triage"].prompt_file is None


def test_the_roles_are_the_names_the_step_looks_them_up_by(found):
    """The roles are the names the step looks them up by."""
    assert found.role_names == (layout.ROLE_TRIAGE, layout.ROLE_EXECUTOR, layout.ROLE_REVIEWER)


def test_an_email_starts_runs_through_the_existing_intake(found):
    """An email starts runs through the existing intake."""
    assert found.manifest.targets == ("event",)
    assert found.manifest.trigger.subscription == "alert-triage-gmail"
    assert callable(load_intake(found))


def test_a_refused_launch_is_told_through_the_hook_the_manifest_names(found):
    """STA-446 review: `[trigger] refused` loads `on_refused` as the worker's
    `build_trigger_consumer` does, so a wrong path or name fails here."""
    hook = load_refused(found)
    assert hook is not None and hook.__name__ == "on_refused"
    assert hook.__module__.endswith(".refusal")


def test_both_step_functions_load(found):
    """Both step functions load."""
    before, after = load_step(found)
    assert callable(before) and callable(after)


def test_the_report_records_every_file_a_role_writes(found):
    """The report records every file a role writes."""
    written = {
        layout.TRIAGE,
        layout.GRADES,
        layout.EXECUTOR_PROMPT,
        layout.VALIDATION,
        layout.OUTCOME,
        layout.PR_BODY,
        "decision.json",
    }
    assert written <= set(found.manifest.report.files)
    assert found.records("evidence/locked-copies.json")


def test_the_instruction_hands_the_graph_the_paths_it_reads(found):
    """The instruction hands the graph the paths it reads."""
    from alert_triage.triage_run import run_paths

    text = found.instruction(
        "event", ["a1"], model="m", skill_dir="/home/skill", out="/home/alert-triage", inputs="/home/inputs"
    )
    assert run_paths(text) == (PurePath("/home/inputs"), PurePath("/home/alert-triage"))


def test_the_event_target_names_the_staged_file(found):
    """The event target names the staged file."""
    assert layout.EVENT == "event.json"
    assert found.manifest.inputs.folder == "inputs"


def test_the_skill_ships_the_graph_project_and_nothing_of_the_trusted_step(found):
    """The skill ships the graph project and nothing of the trusted step."""
    shipped = published_skill_files(found)
    assert "graph/langgraph.json" in shipped and "graph/agent.py" in shipped
    assert not [path for path in shipped if "step/" in path or "intake/" in path or path.startswith("graph/tests")]


def test_the_sandboxed_library_imports_no_trusted_code():
    """The graph project runs in the agent's sandbox, so it never imports the step, the intake or a secret store."""
    forbidden = ("step", "intake", "github_app", "secret_store", "reader_token")
    for path in (GRAPH / "alert_triage").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(alias.name for alias in node.names)]
                assert not any(part in forbidden for name in names for part in name.split(".")), path
            if isinstance(node, ast.Import):
                assert not any(alias.name.split(".")[0] in forbidden for alias in node.names), path


def test_every_name_the_skill_gives_the_executor_is_a_flag_the_command_takes():
    """Every name the skill gives the executor is a flag the command takes."""
    import re

    skill = (PLUGIN / "src/skill/SKILL.md").read_text()
    flags = set(re.findall(r"--[a-z]+", skill))
    assert {"--repo", "--out", "--target", "--branch", "--title", "--note"} <= flags


def test_the_roles_keep_push_log_and_review_receipts_as_traces(found):
    """Both acting roles declare push.log and their .review receipts in traces."""
    roles = {role.name: role for role in found.manifest.roles}
    assert roles["triage"].traces == (".alert-triage/push.log", ".alert-triage/worktree/.review/*.json")
    assert roles["executor"].traces == (".alert-triage/push.log", "repo/.review/*.json")
    assert roles["reviewer"].traces == ()
