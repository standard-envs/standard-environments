"""The shared workflow tag helper, used by bundle indexing and the runtime backfill."""

from ge_api.services import task_runtime_backfill
from ge_cli_core.repo_manifest import task_workflow_tags


def test_bundles_and_backfill_agree_on_team_and_multistep_tags() -> None:
    """A roster is a team unless its launcher is agent, and steps add their own tag."""
    roster = {"metadata": {"team": {"members": [{"name": "lead"}]}}}
    assert task_workflow_tags(roster, has_start_sh=False) == ["team-harness"]
    agent = {
        "metadata": {
            "ge": {"launcher": "agent"},
            "team": {"members": [{"name": "lead"}]},
        }
    }
    assert "team-harness" not in task_workflow_tags(agent, has_start_sh=False)
    mode_only = {"metadata": {"mode": "team"}}
    assert "team-harness" not in task_workflow_tags(mode_only, has_start_sh=False)
    steps = {"steps": [{"name": "one"}], "metadata": {}}
    assert task_workflow_tags(steps, has_start_sh=False) == ["multi-step"]
    package = {"metadata": {"ge": {"launcher": "package"}}}
    assert task_workflow_tags(package, has_start_sh=True) == ["start-sh"]
    assert task_workflow_tags(package, has_start_sh=False) == []
    team_package = {
        "metadata": {
            "ge": {"launcher": "package"},
            "team": {"members": [{"name": "lead"}]},
        }
    }
    assert task_workflow_tags(team_package, has_start_sh=True) == ["team-harness"]


def _bundle(tmp_path, name: str, toml: str):
    """A task folder holding the given task.toml."""
    root = tmp_path / name
    (root / "team/launcher").mkdir(parents=True)
    (root / "task.toml").write_text(toml)
    return root


def test_view_facts_tags_a_team_and_skips_an_agent_launcher(tmp_path) -> None:
    """The backfill's tags follow the launcher, the same rule indexing uses."""
    team = _bundle(
        tmp_path,
        "team",
        '[task]\nname = "o/n"\n[[metadata.team.members]]\nname = "lead"\n',
    )
    runtime, _case = task_runtime_backfill._view_facts(team)
    assert runtime.workflow_tags == ("team-harness",)
    agent = _bundle(
        tmp_path,
        "agent",
        '[task]\nname = "o/n"\n[[metadata.team.members]]\nname = "lead"\n'
        '[metadata.ge]\nlauncher = "agent"\n',
    )
    runtime, _case = task_runtime_backfill._view_facts(agent)
    assert runtime.workflow_tags == ()
