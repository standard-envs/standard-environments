from __future__ import annotations

from types import SimpleNamespace

from starlette.requests import Request

from ge_api.deps import get_object_storage
from ge_api.settings import ApiSettings
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


def _request(app: object) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("test", 443),
            "app": app,
        }
    )


def test_api_and_worker_have_one_services_storage_authority() -> None:
    """Both callers use the storage on their shared services container."""
    authority = object()
    shadow = object()
    services = SimpleNamespace(
        storage=authority,
        runner=SimpleNamespace(),
        runners={},
        model_gateway=SimpleNamespace(),
        secrets=None,
    )
    app = SimpleNamespace(
        state=SimpleNamespace(services=services, bundle_storage=shadow)
    )
    worker = JobService(None, services, WorkerSettings())  # type: ignore[arg-type]

    assert get_object_storage(_request(app)) is authority
    assert worker._services.storage is authority
    assert shadow is not authority


def test_legacy_api_object_store_settings_are_ignored_and_not_fields() -> None:
    legacy_endpoint = "_".join(("s3", "endpoint", "url"))
    legacy_access = "_".join(("s3", "access", "key"))

    settings = ApiSettings.model_validate(
        {legacy_endpoint: "http://localhost:9000", legacy_access: "key"}
    )

    assert legacy_endpoint not in ApiSettings.model_fields
    assert legacy_access not in ApiSettings.model_fields
    assert settings.model_extra is None
