"""Skill intake rejects hostile paths and preserves selected snapshots."""

import io
import zipfile

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.skill2env.sources import github_location, preview_upload, search_skillhub


def skill_zip(files):
    """Make a skill ZIP without any executable intake processing."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return output.getvalue()


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a/b",
        "https://github.com.evil/a/b",
        "https://user@github.com/a/b",
        "https://github.com/a/b?token=secret",
    ],
)
def test_github_requires_unambiguous_public_origin(url):
    """Skill references cannot select another origin or carry credentials."""
    with pytest.raises(ValueError):
        github_location(url)


@pytest.mark.parametrize(
    "name", ["../SKILL.md", "/SKILL.md", "a/../../SKILL.md", "a\\SKILL.md"]
)
async def test_upload_refuses_archive_path_attacks(tmp_path, name):
    """Extraction rejects traversal before creating source objects."""
    storage = LocalFileStorage(tmp_path / "store")
    with pytest.raises(ValueError):
        await preview_upload(storage, skill_zip({name: "unsafe"}))
    assert not list((tmp_path / "store").rglob("*.json"))


async def test_upload_selects_each_skill_with_supporting_files(tmp_path):
    """Multi-skill intake provides separate immutable selectable snapshots."""
    storage = LocalFileStorage(tmp_path / "store")
    sources = await preview_upload(
        storage,
        skill_zip(
            {
                "repo/one/SKILL.md": (
                    "---\nname: one\ndescription: First workflow\n"
                    "license: MIT\n---\nUse references/data.txt"
                ),
                "repo/one/references/data.txt": "input fixture",
                "repo/two/SKILL.md": "---\nname: two\n---\nSecond workflow",
            }
        ),
    )
    assert [source.name for source in sources] == ["one", "two"]
    assert sources[0].file_count == 2
    assert sources[0].license == "MIT"
    restored = tmp_path / "restored"
    await storage.materialise_dir(sources[0].manifest_digest, restored)
    assert (restored / "references/data.txt").read_text() == "input fixture"
    assert not (restored / "two").exists()


def test_skillhub_catalog_is_pinned_and_searchable():
    """Curated entries expose original source and license details."""
    rows, total = search_skillhub("game-developer", 10, 0)
    assert total > 0
    assert rows[0]["path"].startswith("SkillHub/skills/")
    assert rows[0]["license"]
    assert rows[0]["source_url"].startswith("https://github.com/")
    assert len(rows[0]["source_revision"]) == 40


async def test_parent_license_survives_selected_skill(tmp_path):
    """Selecting a nested skill preserves its repository copyright notice."""
    storage = LocalFileStorage(tmp_path / "store")
    sources = await preview_upload(
        storage,
        skill_zip(
            {
                "repo/LICENSE": "Copyright original skill author. MIT.",
                "repo/skill/SKILL.md": "---\nname: skill\n---\nA sample workflow.",
            }
        ),
    )
    restored = tmp_path / "restored"
    await storage.materialise_dir(sources[0].manifest_digest, restored)
    assert (
        (restored / "source-licenses/repo/LICENSE").read_text().startswith("Copyright")
    )


async def test_literal_stars_are_valid_but_yaml_aliases_are_refused(tmp_path):
    """Harmless descriptions keep punctuation while YAML alias expansion is denied."""
    storage = LocalFileStorage(tmp_path / "store")
    sources = await preview_upload(
        storage,
        skill_zip(
            {
                "SKILL.md": (
                    '---\nname: sample\ndescription: "A * B & C"\n---\nWorkflow.'
                ),
            }
        ),
    )
    assert sources[0].description == "A * B & C"
    with pytest.raises(ValueError, match="aliases"):
        await preview_upload(
            storage,
            skill_zip(
                {
                    "SKILL.md": (
                        "---\nname: &name sample\ndescription: *name\n---\nWorkflow."
                    ),
                }
            ),
        )
