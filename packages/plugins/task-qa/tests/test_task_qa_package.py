"""The shipped conversational plugin loads from a standalone plugin directory."""

import shutil
from pathlib import Path

from ge_core.run_plugins import plugin


def test_task_qa_package_loads_without_other_plugins(tmp_path):
    """Image packaging retains the skill and conversation flag without hidden inputs."""
    source = Path(__file__).resolve().parents[1]
    shutil.copytree(source, tmp_path / "task-qa")
    found = plugin("task-qa", tmp_path)
    assert found.manifest.conversational is True
    assert found.skill_entry.is_file()
    instruction = found.instruction("jobs", ["selected-job"], model="fixture", skill_dir="/skills/task-qa", out="/out")
    assert "/skills/task-qa/SKILL.md" in instruction
    assert "selected-job" in instruction
    assert found.omit_suffixes == ()
