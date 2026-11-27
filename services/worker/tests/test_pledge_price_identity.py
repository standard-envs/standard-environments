"""The pledge activation reread includes the request fee in the route identity."""

from types import SimpleNamespace

from ge_worker.service import _pledge_price_identity


def _route(**overrides: object) -> SimpleNamespace:
    """One route identity, with a test's overrides applied last."""
    fields: dict[str, object] = {
        "job_id": "job",
        "gateway_id": "gateway",
        "key_alias": "alias",
        "secret_ref": "secret",
        "model": "model",
        "protocol": "openai",
        "provider": "cheaperinference",
        "credential_id": "credential",
        "credential_secret_ref": "credential-secret",
        "upstream_model": "upstream",
        "deployment_alias": "deployment",
        "input_cost_per_token": 0.0000025,
        "output_cost_per_token": 0.000015,
        "cache_read_input_token_cost": None,
        "cache_creation_input_token_cost": None,
        "catalog_observed_at": None,
        "catalog_endpoint": "https://example.test/models",
        "request_cost": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_pledge_identity_changes_when_only_the_request_fee_does() -> None:
    """A route whose only change is the request fee is not the admitted route."""
    admitted = _route(request_cost=None)
    refreshed = _route(request_cost=0.01)
    assert _pledge_price_identity(admitted) != _pledge_price_identity(refreshed)
