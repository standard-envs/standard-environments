"""Creation kinds require registered platform lifecycle handlers."""

import pytest


def test_creation_plugin_requires_platform_lifecycle(monkeypatch):
    """Registered creation kinds cannot fall through to ordinary Harbor ingestion."""
    import ge_api.plugins.registry as registry
    from ge_core.plugins.registry import task_creation_plugins

    for plugin in task_creation_plugins():
        assert registry.lifecycle_for(plugin.job_kind).plugin is plugin
    assert registry.lifecycle_for("harbor_run") is None
    monkeypatch.setattr(registry, "job_plugin_lifecycles", lambda: ())
    with pytest.raises(ValueError, match="no platform lifecycle"):
        registry.lifecycle_for("skill2env_generate")
