"""The shared workflow tag helper, used by bundle indexing and the runtime backfill."""

from ge_api.services import task_runtime_backfill
from ge_cli_core.repo_manifest import task_workflow_tags


def test_bundles_and_backfill_agree_on_team_and_multistep_tags() -> None:
    """A roster is a team unless its launcher is agent, and steps add their own tag."""
    roster = {"metadata": {"team": {"members": [{"name": "lead"}]}}}
    assert task_workflow_tags(roster, has_start_sh=False) == ["team-harness"]
    agent = {"metadata": {"ge": {"launcher": "agent"},
                          "team": {"members": [{"name": "lead"}]}}}
    assert "team-harness" not in task_workflow_tags(agent, has_start_sh=False)
    mode_only = {"metadata": {"mode": "team"}}
    assert "team-harness" not in task_workflow_tags(mode_only, has_start_sh=False)
    steps = {"steps": [{"name": "one"}], "metadata": {}}
    assert task_workflow_tags(steps, has_start_sh=False) == ["multi-step"]
    package = {"metadata": {"ge": {"launcher": "package"}}}
    assert task_workflow_tags(package, has_start_sh=True) == ["start-sh"]
    assert task_workflow_tags(package, has_start_sh=False) == []
    team_package = {"metadata": {"ge": {"launcher": "package"},
                                 "team": {"members": [{"name": "lead"}]}}}
    assert task_workflow_tags(team_package, has_start_sh=True) == ["team-harness"]


def test_view_facts_tags_a_team_bundle(tmp_path) -> None:
    """The backfill reads the tags from the bundle, not from has_team alone."""
    root = tmp_path / "bundle"
    (root / "team/launcher").mkdir(parents=True)
    (root / "task.toml").write_text(
        '[task]\nname = "o/n"\n[[metadata.team.members]]\nname = "lead"\n'
        '[metadata.ge]\nlauncher = "agent"\n'
    )
    (root / "team/launcher/start.sh").write_text("#!/bin/sh\n")
    runtime, _case = task_runtime_backfill._view_facts(root)
    assert "team-harness" not in runtime.workflow_tags
    assert "start-sh" not in runtime.workflow_tags
