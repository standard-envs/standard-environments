"""Default authoring uses the ordinary source builder and owns its cleanup."""

import pytest

from ge_core.config import Skill2EnvSettings
from ge_core.harbor.source_approval import approved_source_images
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.plugins.skill2env._upstream.generator import DEFAULT_CODEX_VERSION


@pytest.mark.parametrize("failure", [None, "build", "author"])
async def test_default_creator_build_uses_bundled_recipe_and_cleans_up(
    tmp_path, monkeypatch, failure
):
    """Only the bundled recipe and lockfiles enter the build context."""
    from ge_core.plugins.skill2env import creator_image as module

    (tmp_path / "auth.json").write_text('{"canary":"NOT_A_CREDENTIAL"}')
    observed = {}

    class Builder:
        """Observe the shared builder port with production-shaped inspected sources."""

        def __init__(self, sources, role, evidence, **kwargs):
            """Capture the actual immutable approvals and minimal build context."""
            recipe = sources.recipes[0]
            observed["files"] = {path.name for path in recipe.context.iterdir()}
            observed["args"] = recipe.args
            observed["approvals"] = approved_source_images(sources.task_root, sources)
            observed["hosts"] = read_build_network_policy(
                sources.task_root
            ).allowed_hosts
            observed["state"] = kwargs["state"]

        async def build(self, timeout):
            """Return a unique image tag or simulate a failed build."""
            if failure == "build":
                raise RuntimeError("build failed")
            return {"main": "ge-task-build-owned:environment-main"}

        async def close(self):
            """Record cleanup on success and on either failure boundary."""
            observed["cleaned"] = True

    monkeypatch.setattr(module, "TaskImageBuilder", Builder)
    settings = Skill2EnvSettings()

    async def run():
        """Keep the built image alive throughout the authoring call."""
        async with module.creator_image(
            tmp_path,
            None,
            cpus=settings.cpus,
            memory_mb=settings.memory_mb,
            build_allowed_hosts=settings.build_allowed_hosts,
        ) as image:
            assert image == "ge-task-build-owned:environment-main"
            assert not observed.get("cleaned")
            if failure == "author":
                raise RuntimeError("author failed")

    if failure:
        with pytest.raises(RuntimeError, match=failure):
            await run()
    else:
        await run()
    assert observed["cleaned"]
    assert observed["files"] == {
        "Dockerfile",
        "generator-package.json",
        "generator-package-lock.json",
    }
    assert observed["args"] == {"CODEX_VERSION": DEFAULT_CODEX_VERSION}
    assert all("@sha256:" in image for image in observed["approvals"].values())
    assert "snapshot.debian.org" in observed["hosts"]
    assert observed["state"] == tmp_path / "creator-build-state"


async def test_operator_creator_override_does_not_build(tmp_path):
    """An explicit immutable CLI image preserves the existing override behavior."""
    from ge_core.plugins.skill2env import creator_image as module

    image = "sha256:" + "a" * 64
    async with module.creator_image(
        tmp_path, image, cpus=2, memory_mb=4096, build_allowed_hosts=[]
    ) as selected:
        assert selected == image
        assert not list(tmp_path.iterdir())
