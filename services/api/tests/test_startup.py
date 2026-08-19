"""The HTTP control plane does not require the optional execution binary."""

from pathlib import Path

from ge_api.main import create_app, lifespan
from ge_api.settings import ApiSettings
from ge_core.adapters.local_runner import LocalHarborRunner


async def test_api_only_process_starts_without_harbor(
    tmp_path: Path, monkeypatch
) -> None:
    from ge_core.config import get_settings

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "GE_RUNNER__HARBOR_BIN", str(tmp_path / "not-installed" / "harbor")
    )
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings(s3_endpoint_url=None))
        async with lifespan(app):
            assert isinstance(app.state.services.runner, LocalHarborRunner)
    finally:
        # Do not leak a Settings object pointing at tmp_path into a later test
        # when collection order or randomization changes.
        get_settings.cache_clear()
