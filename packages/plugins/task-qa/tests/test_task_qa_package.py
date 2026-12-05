"""The shipped conversational plugin loads from a standalone plugins directory."""

import shutil
from pathlib import Path

from ge_core.run_plugins import SHARED_FOLDER, copy_skill, plugin


def test_task_qa_package_loads_without_other_plugins(tmp_path):
    """Image packaging retains the skill and conversation flag without hidden inputs; the
    shared components it bakes are the only folder it needs beside its own."""
    source = Path(__file__).resolve().parents[1]
    shutil.copytree(source, tmp_path / "task-qa")
    shutil.copytree(source.parent / SHARED_FOLDER, tmp_path / SHARED_FOLDER)
    found = plugin("task-qa", tmp_path)
    assert found.manifest.conversational is True
    assert found.skill_entry.is_file()
    instruction = found.instruction("jobs", ["selected-job"], model="fixture", skill_dir="/skills/task-qa", out="/out")
    assert "/skills/task-qa/SKILL.md" in instruction
    assert "selected-job" in instruction
    assert found.omit_suffixes == ()


def test_the_baked_skill_carries_the_failure_analysis_method_its_entry_names(tmp_path):
    """Issue #2341's method reached only run-analysis's brief, so Task QA judged outputs without it:
    the baked skill holds the shared METHOD.md at the path SKILL.md tells the agent to read."""
    found = plugin("task-qa", Path(__file__).resolve().parents[2])
    copy_skill(found, tmp_path / "skill")
    method = tmp_path / "skill" / "failure-analysis" / "METHOD.md"
    assert method.is_file() and "## Grader analysis" in method.read_text(encoding="utf-8")
    assert "`failure-analysis/METHOD.md` beside this file" in (tmp_path / "skill" / "SKILL.md").read_text()
