"""Direct unit tests for self-hosted endpoint model action HTTP routes."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest
from endpoints_api_fakes import (
    _endpoint_row,
    _FakeSession,
    _model_row,
    _principal,
    _raise,
    _request,
    _ret,
    _services,
    _spy_model_read,
)
from fastapi import HTTPException

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.routers import endpoints
from ge_api.schemas import EndpointModelDeclare, EndpointModelSamplingSet
from ge_api.services.endpoints import EndpointNotFound, EndpointRefused


async def test_declare_user_endpoint_model_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """declare_user_endpoint_model commits on success and maps 404/409."""
    endpoint = _endpoint_row(endpoint_id=UUID(int=80))
    model = _model_row(endpoint)
    session = _FakeSession()
    model_reads = _spy_model_read(monkeypatch)

    declared_calls: list[tuple[object, ModelEndpoint, str, str | None]] = []

    async def fake_declare(
        sess, ep: ModelEndpoint, *, gateway_alias: str, value: str | None
    ) -> EndpointModel:
        """Record forwarded quantization arguments and return *model*."""
        declared_calls.append((sess, ep, gateway_alias, value))
        return model

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(endpoint))
    monkeypatch.setattr(endpoints, "declare_model_quantization", fake_declare)

    out_set = await endpoints.declare_user_endpoint_model(
        endpoint.endpoint_id,
        model.gateway_alias,
        EndpointModelDeclare(declared_quantization="Q4_K_M"),
        _principal(),
        session,
    )
    out_clear = await endpoints.declare_user_endpoint_model(
        endpoint.endpoint_id,
        model.gateway_alias,
        EndpointModelDeclare(declared_quantization=None),
        _principal(),
        session,
    )
    assert declared_calls == [
        (session, endpoint, model.gateway_alias, "Q4_K_M"),
        (session, endpoint, model.gateway_alias, None),
    ]
    assert session.events == ["commit", "commit"]
    assert model_reads == [(model, endpoint, out_set), (model, endpoint, out_clear)]

    for err, expected_code, expected_detail in (
        (EndpointNotFound("missing"), 404, "model not found"),
        (EndpointRefused("already known"), 409, "already known"),
    ):
        err_session = _FakeSession()
        monkeypatch.setattr(
            endpoints,
            "declare_model_quantization",
            lambda *a, _err=err, **kw: _raise(_err),
        )
        with pytest.raises(HTTPException) as exc_info:
            await endpoints.declare_user_endpoint_model(
                endpoint.endpoint_id,
                model.gateway_alias,
                EndpointModelDeclare(declared_quantization=None),
                _principal(),
                err_session,
            )
        assert exc_info.value.status_code == expected_code
        assert exc_info.value.detail == expected_detail
        assert err_session.events == []


async def test_set_user_endpoint_model_sampling_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """set_user_endpoint_model_sampling commits on success, 404/409 on failure."""
    endpoint = _endpoint_row(endpoint_id=UUID(int=90))
    model = _model_row(endpoint)
    resolver = object()
    seen: dict[str, object] = {}
    session = _FakeSession()
    model_reads = _spy_model_read(monkeypatch)

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(endpoint))

    async def fake_set(sess, sec, cfg, proxy, ep, *, gateway_alias, sampling, resolver):
        """Record sampling arguments forwarded from the handler."""
        del sess, sec, cfg, proxy, ep
        seen.update(
            {"alias": gateway_alias, "sampling": sampling, "resolver": resolver}
        )
        return model

    monkeypatch.setattr(endpoints, "set_model_sampling", fake_set)
    body = EndpointModelSamplingSet(sampling={"temperature": 0.4})

    out = await endpoints.set_user_endpoint_model_sampling(
        endpoint.endpoint_id,
        model.gateway_alias,
        body,
        _request(endpoint_resolver=resolver),
        _principal(),
        session,
        _services(),
    )
    assert seen == {
        "alias": model.gateway_alias,
        "sampling": body.values(),
        "resolver": resolver,
    }
    assert session.events == ["commit"]
    assert model_reads == [(model, endpoint, out)]

    for err, expected_code, expected_events in (
        (EndpointNotFound("missing"), 404, []),
        (EndpointRefused("rejected"), 409, ["commit"]),
    ):
        err_session = _FakeSession()
        monkeypatch.setattr(
            endpoints,
            "set_model_sampling",
            lambda *a, _err=err, **kw: _raise(_err),
        )
        with pytest.raises(HTTPException) as exc_info:
            await endpoints.set_user_endpoint_model_sampling(
                endpoint.endpoint_id,
                model.gateway_alias,
                body,
                _request(),
                _principal(),
                err_session,
                _services(),
            )
        assert exc_info.value.status_code == expected_code
        assert err_session.events == expected_events


async def test_certify_user_endpoint_judge_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """certify_user_endpoint_judge forwards judge_transport and maps 404/409."""
    endpoint = _endpoint_row(endpoint_id=UUID(int=100))
    model = _model_row(endpoint)
    judge_transport = object()
    seen: dict[str, object] = {}
    model_reads = _spy_model_read(monkeypatch)

    monkeypatch.setattr(endpoints, "read_endpoint", lambda s, **kw: _ret(endpoint))

    async def fake_certify(sess, proxy, ep, *, gateway_alias_value, transport):
        """Record judge certification args and return *model*."""
        del sess, proxy, ep
        seen.update({"alias": gateway_alias_value, "transport": transport})
        return model, SimpleNamespace(ok=True)

    monkeypatch.setattr(endpoints, "certify_endpoint_judge", fake_certify)

    out = await endpoints.certify_user_endpoint_judge(
        endpoint.endpoint_id,
        model.gateway_alias,
        _principal(),
        _FakeSession(),
        _services(),
        _request(judge_transport=judge_transport),
    )
    assert seen == {"alias": model.gateway_alias, "transport": judge_transport}
    assert model_reads == [(model, endpoint, out)]

    for err, expected_code, expected_detail in (
        (EndpointNotFound("missing"), 404, "model not found"),
        (EndpointRefused("bad judge"), 409, "bad judge"),
    ):
        monkeypatch.setattr(
            endpoints,
            "certify_endpoint_judge",
            lambda *a, _err=err, **kw: _raise(_err),
        )
        with pytest.raises(HTTPException) as exc_info:
            await endpoints.certify_user_endpoint_judge(
                endpoint.endpoint_id,
                model.gateway_alias,
                _principal(),
                _FakeSession(),
                _services(),
                _request(),
            )
        assert exc_info.value.status_code == expected_code
        assert exc_info.value.detail == expected_detail
