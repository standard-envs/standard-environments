"""Plan and verify share exact-digest source discovery without publishing it."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api import cli
from ge_api.services import dataset_images as di

TARGET = "registry.example/approved/base@sha256:" + "a" * 64


@pytest.mark.parametrize("action", ["plan", "verify"])
@pytest.mark.parametrize("force", [False, True])
async def test_cli_reports_missing_source_digest_from_one_inventory(
    tmp_path, monkeypatch, capsys, action, force
):
    """Report a missing approved digest without starting image publication."""
    session = AsyncMock()

    @asynccontextmanager
    async def scope():
        yield session

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(
        cli,
        "get_api_settings",
        lambda: SimpleNamespace(image_build_host=None, dataset_catalog_root="/catalog"),
    )
    monkeypatch.setattr(
        cli, "get_settings", lambda: SimpleNamespace(bundle_root=tmp_path)
    )
    monkeypatch.setattr(cli, "batch_registry", lambda *_: "registry.example/test")
    monkeypatch.setattr(cli, "build_object_storage", lambda _: object())
    monkeypatch.setattr(cli, "dataset_dir_for", AsyncMock(return_value="example"))
    inventory = AsyncMock(
        return_value=(
            ["shared:1"],
            ["task/environment/main"],
            {"task/source/alpine:3.22": TARGET},
        )
    )
    monkeypatch.setattr(di, "_dataset_image_inventory", inventory)
    mapping = AsyncMock(
        return_value={"shared:1": "registry.example/shared@sha256:" + "b" * 64}
    )
    monkeypatch.setattr(di, "current_mapping", mapping)
    publisher = SimpleNamespace(
        plan=AsyncMock(
            return_value=di.ImagePlan("shared:1", "push", "registry.example/shared:1")
        ),
        registry_digest=AsyncMock(return_value=None),
    )

    async def plans(*args, **kwargs):
        """Yield the configured planning result or refusal for the CLI."""
        try:
            result = await publisher.plan(*args, **kwargs)
        except di.ImagePublishError as exc:
            yield exc
        else:
            yield result

    publisher.plans = plans
    monkeypatch.setattr(cli, "DatasetImagePublisher", lambda **_: publisher)
    result = await cli._run_dataset_images(
        SimpleNamespace(
            dataset="example",
            all=False,
            action=action,
            force=force,
        )
    )
    output = capsys.readouterr().out
    assert "task/source/alpine:3.22" in output and TARGET in output
    assert "task/environment/main\tbuild_on_run" in output
    if action == "plan":
        assert result == 0  # Missing images are diagnostic; verify is the gate.
        assert f"unavailable\t{TARGET}" in output
        assert "shared:1\tpush\tregistry.example/shared:1" in output
    else:
        assert result == 1
    assert inventory.await_count == 1
    assert mapping.call_args.args[1] == ["shared:1"]
    publisher.registry_digest.assert_awaited_once_with(TARGET)
    assert publisher.plan.call_args.kwargs["force"] is (force and action == "plan")

    # Plan retains its existing nonzero error contract for an unplannable image.
    if action == "plan":
        publisher.plan.side_effect = di.ImagePublishError(
            "image_unbuildable", "shared:1"
        )
        result = await cli._run_dataset_images(
            SimpleNamespace(
                dataset="example",
                all=False,
                action="plan",
                force=force,
            )
        )
        assert result == 1
        assert "image_unbuildable" in capsys.readouterr().out
