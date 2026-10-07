"""Every load-setting registry row has its column on a model and on a route, and its
field on the load request, so a new row without them fails here."""

from __future__ import annotations

from ge_api.db.load_setting_columns import read_load_settings, write_load_settings
from ge_api.db.tables import EndpointModel
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.schemas import StudioLoadRequest
from ge_core.models.load_settings import LOAD_SETTINGS


def test_every_registry_row_has_its_columns_and_its_request_field() -> None:
    """Each registry row has a column on both tables and a load request field."""
    for setting in LOAD_SETTINGS:
        assert f"load_{setting.name}" in EndpointModel.__table__.columns
        assert f"model_load_{setting.name}" in JobGatewayRoute.__table__.columns
        assert setting.name in StudioLoadRequest.model_fields


def test_a_models_settings_round_trip_through_its_columns() -> None:
    """Settings written to a model row read back equal, and an absent one clears."""
    model = EndpointModel()
    model.load_settings = {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ("--top-k", "1"),
    }
    assert model.load_cache_type_kv == "q8_0"
    assert model.load_llama_extra_args == ["--top-k", "1"]
    assert model.load_speculative_type is None
    assert read_load_settings(model, "load_") == {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ("--top-k", "1"),
    }
    write_load_settings(model, "load_", None)
    assert model.load_settings == {}
    assert model.load_llama_extra_args is None


def test_the_load_request_names_only_the_settings_it_was_given() -> None:
    """The request body's settings are the ones given, by registry name."""
    request = StudioLoadRequest(
        context_length=4096, lanes=1, cache_type_kv="q8_0", llama_extra_args=["-x"]
    )
    assert request.settings() == {"cache_type_kv": "q8_0", "llama_extra_args": ("-x",)}
    assert StudioLoadRequest(context_length=4096, lanes=1).settings() == {}
