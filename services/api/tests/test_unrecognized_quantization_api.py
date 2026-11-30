"""A server-stated build the vocabulary rejects: the mark, the digest, and the owner's
declaration over it, through the endpoints API."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload
from test_endpoints_api import (  # noqa: F401  (relay_services is an autouse fixture)
    LLAMA_CPP_MODELS,
    LLAMA_CPP_PROPS,
    LLAMA_CPP_ROUTES,
    LLAMA_CPP_SLOTS,
    QWEN,
    RECORDED_STUDIO_MODELS,
    FakeResolver,
    FakeServer,
    _public_endpoint,
    _recorded_status,
    _refresh_models,
    _studio_endpoint,
    _studio_server,
    _with_quant,
    relay_services,
)

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.services import endpoints
from ge_api.testing import as_user
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import ProbedModel, ProbeResult, ProbeTarget
from ge_core.config import Settings
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    ServerKind,
    gateway_alias,
)
from ge_core.ports.identity import Role


async def test_a_kind_change_is_read_from_the_committed_row_under_the_lock(
    isolated_engine, tmp_path
) -> None:
    """A relay endpoint whose kind another transaction changed since it was loaded is
    compared against the committed kind, so the old kind's mark is dropped."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    owner = f"kind-race-{uuid4().hex}"
    model_id = "test/model"
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        endpoint = ModelEndpoint(
            user_id=owner,
            label="Kind race",
            access=EndpointAccess.RELAY,
            connector_secret_ref="connector",
            status=EndpointStatus.CONNECTED,
            server_kind=ServerKind.LLAMACPP,
            confirmed_server_kind=ServerKind.LLAMACPP,
        )
        seed.add(endpoint)
        await seed.flush()
        endpoint_id = endpoint.endpoint_id
        seed.add(
            EndpointModel(
                endpoint_id=endpoint_id,
                model_id=model_id,
                display_name="Model",
                gateway_alias=gateway_alias(endpoint_id, model_id),
                quantization_unrecognized=True,
                rejected_quantization_digest="d" * 64,
                seen_at=datetime.now(UTC),
            )
        )
        await seed.commit()
    store = LocalFileSecretStore(tmp_path / "secrets")
    settings = Settings(_env_file=None)
    target = ProbeTarget("http://127.0.0.1:9", "127.0.0.1")
    result = ProbeResult(ServerKind.LLAMACPP, (ProbedModel(model_id, "Model"),), False)
    async with factory() as api:
        loaded = await api.scalar(
            sa.select(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint_id)
            .options(selectinload(ModelEndpoint.models))
        )
        async with factory() as other:
            await other.execute(
                sa.update(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .values(
                    server_kind=ServerKind.LMSTUDIO,
                    confirmed_server_kind=ServerKind.LMSTUDIO,
                )
            )
            await other.commit()

        await endpoints.refresh_endpoint(
            api,
            store,
            settings,
            None,
            loaded,
            prior_probe=(datetime.now(UTC), target, result),
        )
        await api.commit()

    async with factory() as reader:
        marked = await reader.scalar(
            sa.select(EndpointModel.quantization_unrecognized).where(
                EndpointModel.endpoint_id == endpoint_id
            )
        )
    assert marked is False


class _PassingJudge:
    """A judge transport that always answers the RewardKit-shaped pass."""

    async def post(self, url, *, headers, json_body):
        """Answer a pass verdict."""
        content = '{"verdict": "pass", "reason": "READY"}'
        return 200, json.dumps(
            {"choices": [{"message": {"content": content}}]}
        ).encode()


async def _declare_and_certify(client, api_app, headers, endpoint_id, alias) -> None:
    """Declare Q4_K_M on the model, then pass its judge certification."""
    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    assert declared.status_code == 200, declared.text
    api_app.state.judge_transport = _PassingJudge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certified.json()["judge_certified"] is True, certified.text


async def test_a_stated_build_the_vocabulary_rejects_is_unknown_not_the_declaration(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """A llama.cpp server that now states a build outside the vocabulary leaves the
    model's build unknown, whatever the owner declared; a silent refresh keeps it so."""
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/models"): (200, LLAMA_CPP_MODELS),
            ("GET", "/props"): (200, LLAMA_CPP_PROPS),
            ("GET", "/slots"): (200, LLAMA_CPP_SLOTS),
        }
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Unsloth",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    await _declare_and_certify(
        client, api_app, headers, endpoint_id, model["gateway_alias"]
    )

    rejected = json.loads(json.dumps(LLAMA_CPP_MODELS))
    rejected["data"][0]["meta"]["ftype"] = "Q9_K_M - 9 bpw"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, rejected)
    api_app.state.endpoint_transport.routes[("GET", "/props")] = (503, {})
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    assert model["quantization"] is None
    assert model["quantization_source"] is None
    assert model["declared_quantization"] == "Q4_K_M"
    assert model["judge_certified"] is False

    silent = json.loads(json.dumps(LLAMA_CPP_MODELS))
    del silent["data"][0]["meta"]["ftype"]
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, silent)
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    assert model["quantization"] is None
    assert model["quantization_unrecognized"] is True
    assert model["quantization_source"] is None


async def test_a_studio_build_the_vocabulary_rejects_is_unknown_not_the_declaration(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Studio's active build is read from its status; one outside the vocabulary
    leaves the build unknown, whatever the owner declared, and voids the certificate."""
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport = _studio_server(
        RECORDED_STUDIO_MODELS, "v1_status_loaded.json"
    )
    models = await _refresh_models(client, endpoint_id, headers)
    alias = models[QWEN]["gateway_alias"]
    assert models[QWEN]["quantization"] == "UD-IQ1_M"
    await _declare_and_certify(client, api_app, headers, endpoint_id, alias)

    status = _recorded_status("v1_status_loaded.json")
    status["gguf_variant"] = "Q9_K_M"
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (200, status)
    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization"] is None
    assert models[QWEN]["quantization_source"] is None
    assert models[QWEN]["declared_quantization"] == "Q4_K_M"
    assert models[QWEN]["judge_certified"] is False


async def _marked_llama_cpp_model(client, users, api_app) -> tuple[str, dict]:
    """A llama.cpp endpoint whose model's server states the build Q9_K_M, rejected."""
    endpoint_id = await _public_endpoint(client, users, api_app)
    rejected = json.loads(json.dumps(LLAMA_CPP_MODELS))
    rejected["data"][0]["meta"]["ftype"] = "Q9_K_M - 9 bpw"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, rejected)
    api_app.state.endpoint_transport.routes[("GET", "/props")] = (503, {})
    models = await _refresh_models(client, endpoint_id, as_user(users["contributor"]))
    model = models[QWEN]
    assert model["quantization"] is None
    return endpoint_id, model


async def _stored_as(session, endpoint_id: str, kind: ServerKind) -> None:
    """Store `kind` on the endpoint, as the first refresh that saw this server did."""
    endpoint = await session.get(ModelEndpoint, UUID(endpoint_id))
    endpoint.server_kind = endpoint.confirmed_server_kind = kind
    await session.commit()


async def test_a_declaration_after_the_server_stated_a_rejected_build_applies(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """The mark guards a stale declaration; one the owner makes afterwards is a
    conscious override, so it names the build and the Declare form goes away."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)

    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )

    assert declared.status_code == 200, declared.text
    assert declared.json()["quantization"] == "Q4_K_M"
    assert declared.json()["quantization_source"] == "declared"


async def test_clearing_an_override_puts_the_rejected_build_back_in_force(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Clearing the declaration made over a rejected build marks the row again, so
    nothing admits it with no build before the next probe re-states the report."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    path = f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}"
    await client.patch(path, json={"declared_quantization": "Q4_K_M"}, headers=headers)

    cleared = await client.patch(
        path, json={"declared_quantization": None}, headers=headers
    )

    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["quantization"] is None
    assert cleared.json()["quantization_unrecognized"] is True


async def test_a_declaration_made_while_marked_keeps_a_certificate_honest(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """The declaration changes the effective build from unknown to a named one, so a
    certificate proven on another build is voided, as for any effective-build change."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == model["gateway_alias"])
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )

    assert declared.json()["judge_certified"] is False


async def test_a_route_edit_clears_the_rejected_build_mark(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A new URL is a different server, so a mark its predecessor earned is dropped
    and the owner's declaration applies again, as a judge certification is dropped."""
    headers = as_user(users["contributor"])
    silent = json.loads(json.dumps(LLAMA_CPP_MODELS))
    del silent["data"][0]["meta"]["ftype"]
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, silent)
    api_app.state.endpoint_resolver = FakeResolver(
        {"models.example.com": ("1.1.1.1",), "other.example.com": ("1.1.1.2",)}
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == model["gateway_alias"])
        .values(declared_quantization="Q4_K_M")
    )
    await session.commit()

    edited = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://other.example.com"},
        headers=headers,
    )

    assert edited.status_code == 200, edited.text
    row = await session.scalar(
        sa.select(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .execution_options(populate_existing=True)
    )
    assert row.effective_quantization == "Q4_K_M"
    assert row.quantization_unrecognized is False

    again = json.loads(json.dumps(LLAMA_CPP_MODELS))
    again["data"][0]["meta"]["ftype"] = "Q9_K_M - 9 bpw"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, again)
    models = await _refresh_models(client, endpoint_id, headers)
    assert models[QWEN]["quantization_unrecognized"] is True
    assert models[QWEN]["quantization"] is None


async def test_a_refresh_that_finds_another_server_kind_clears_the_mark(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """The same model id on a different kind of server is a different report: a mark
    the old kind earned does not carry, and a stated declaration stands again."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    await _stored_as(session, endpoint_id, ServerKind.LLAMACPP)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == model["gateway_alias"])
        .values(declared_quantization="Q4_K_M")
    )
    await session.commit()
    silent = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    for row in silent["data"]:
        row.pop("quant", None)
    api_app.state.endpoint_transport = _studio_server(silent)

    models = await _refresh_models(client, endpoint_id, headers)

    assert QWEN in models, models.keys()
    row = await session.scalar(
        sa.select(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .execution_options(populate_existing=True)
    )
    assert row.quantization_unrecognized is False
    assert models[QWEN]["quantization"] == "Q4_K_M"


async def test_a_mark_flip_on_an_unknown_build_voids_the_certificate(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """A certified model with no known build whose server now states a rejected one
    is refused at admission, so its certificate no longer holds, as on the worker."""
    headers = as_user(users["contributor"])
    plain = json.loads(json.dumps(LLAMA_CPP_MODELS))
    plain["data"][0]["id"] = "qwen3-plain"
    del plain["data"][0]["meta"]["ftype"]
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {**LLAMA_CPP_ROUTES, ("GET", "/v1/models"): (200, plain)}
    )
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Plain",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    models = await _refresh_models(client, endpoint_id, headers)
    alias = models["qwen3-plain"]["gateway_alias"]
    api_app.state.judge_transport = _PassingJudge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certified.json()["judge_certified"] is True, certified.text

    plain["data"][0]["quant"] = "fp16-mixed"
    models = await _refresh_models(client, endpoint_id, headers)

    assert models["qwen3-plain"]["quantization_unrecognized"] is True
    assert models["qwen3-plain"]["judge_certified"] is False


async def test_a_judge_whose_build_is_unknown_cannot_be_certified(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """A certificate proves one build, so a GGUF model whose build is unknown is
    refused certification, as the judge catalog already leaves it out."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    api_app.state.judge_transport = _PassingJudge()

    refused = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}"
        "/certify-judge",
        headers=headers,
    )

    assert refused.status_code == 409, refused.text
    assert "declare the build" in refused.text


async def test_a_declaration_survives_a_refresh_that_states_the_same_rejected_build(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """The owner declared after seeing this build, so the server stating it again is
    no change: the declaration keeps standing in and a certificate holds."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    alias = model["gateway_alias"]
    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    assert declared.status_code == 200, declared.text
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization"] == "Q4_K_M"
    assert models[QWEN]["quantization_source"] == "declared"
    assert models[QWEN]["quantization_unrecognized"] is False
    assert models[QWEN]["judge_certified"] is True


async def test_a_refresh_that_states_another_rejected_build_voids_the_declaration(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A different rejected build is a changed server: the override goes, the model is
    unknown again and the certificate is voided."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    alias = model["gateway_alias"]
    await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()
    other = json.loads(json.dumps(LLAMA_CPP_MODELS))
    other["data"][0]["meta"]["ftype"] = "Q9_K_L - 9 bpw"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, other)

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization"] is None
    assert models[QWEN]["quantization_unrecognized"] is True
    assert models[QWEN]["judge_certified"] is False


async def test_a_kind_change_clears_the_mark_on_a_model_the_new_catalog_omits(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A model the new kind of server no longer lists loses the old kind's mark too,
    and a certificate proven under it is voided once its effective build changes."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    await _stored_as(session, endpoint_id, ServerKind.LLAMACPP)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == model["gateway_alias"])
        .values(
            declared_quantization="Q4_K_M",
            model_format="mlx",
            judge_certified_at=datetime.now(UTC),
        )
    )
    await session.commit()
    other = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    other["data"] = [{"id": "someone/Else-GGUF"}]
    api_app.state.endpoint_transport = _studio_server(other)

    await _refresh_models(client, endpoint_id, headers)

    row = await session.scalar(
        sa.select(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .execution_options(populate_existing=True)
    )
    assert row.disappeared_at is not None
    assert row.quantization_unrecognized is False
    assert row.rejected_quantization_digest is None
    assert row.model_format is None
    assert row.judge_certified_at is None


async def test_a_declared_build_the_server_starts_reporting_keeps_the_certificate(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """The effective build does not change when the server reports what the owner
    declared, so the certificate proven on it stands."""
    headers = as_user(users["contributor"])
    plain = json.loads(json.dumps(LLAMA_CPP_MODELS))
    del plain["data"][0]["meta"]["ftype"]
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {
            **LLAMA_CPP_ROUTES,
            ("GET", "/v1/models"): (200, plain),
            ("GET", "/props"): (503, {}),
        }
    )
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Plain",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    models = await _refresh_models(client, endpoint_id, headers)
    (listed,) = models.values()
    await _declare_and_certify(
        client, api_app, headers, endpoint_id, listed["gateway_alias"]
    )
    plain["data"][0]["meta"]["ftype"] = "Q4_K_M - 4.8 bpw"

    models = await _refresh_models(client, endpoint_id, headers)

    (listed,) = models.values()
    assert listed["quantization_source"] == "probed"
    assert listed["judge_certified"] is True


@pytest.mark.parametrize("model_format", ["safetensors", "mlx"])
def test_a_marked_model_known_not_to_be_gguf_stays_admissible(
    model_format: str,
) -> None:
    """The mark binds a model not known to be another format, so a non-GGUF model whose
    server stated a rejected build, with no declaration, is not refused for it."""
    row = EndpointModel(
        endpoint_id=uuid4(),
        model_id="org/Model",
        display_name="Model",
        model_format=model_format,
        quantization_unrecognized=True,
        rejected_quantization_digest="d" * 64,
    )

    assert endpoints.model_reproducibility_refusal(row) is None


async def test_a_build_only_the_props_folder_names_does_not_clear_a_stored_rejection(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A later refresh whose catalog states nothing but whose `/props` folder names a
    build is silent about the server's own report, so the stored rejection stands."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    rejected = json.loads(json.dumps(LLAMA_CPP_MODELS))
    rejected["data"][0]["meta"]["ftype"] = "Q9_K_M - 9 bpw"
    routes = api_app.state.endpoint_transport.routes
    routes[("GET", "/v1/models")] = (200, rejected)
    models = await _refresh_models(client, endpoint_id, headers)
    assert models[QWEN]["quantization_unrecognized"] is True
    silent = json.loads(json.dumps(LLAMA_CPP_MODELS))
    del silent["data"][0]["meta"]["ftype"]
    routes[("GET", "/v1/models")] = (200, silent)

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization_unrecognized"] is True
    assert models[QWEN]["quantization"] is None


async def test_a_kind_change_does_not_carry_the_old_format_onto_a_rejected_build(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A format the old kind of server stated says nothing about this one's report, so
    a model that was mlx and now states a rejected GGUF build is marked, not hidden."""
    headers = as_user(users["contributor"])
    alias = "unsloth/Qwen3.8-Flash-Next-GGUF"
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    await _refresh_models(client, endpoint_id, headers)
    await _stored_as(session, endpoint_id, ServerKind.LLAMACPP)
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == alias)
    )
    row.model_format = "mlx"
    await session.commit()
    api_app.state.endpoint_transport = _studio_server(_with_quant("Q9_K_M"))

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[alias]["model_format"] is None
    assert models[alias]["quantization_unrecognized"] is True


async def test_a_props_outage_reading_llama_cpp_as_generic_keeps_the_stored_rejection(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """With `/props` down llama.cpp reads as an OpenAI-compatible server, which is the
    detector falling back, not another server, so a held rejection stays in force."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    rejected = json.loads(json.dumps(LLAMA_CPP_MODELS))
    rejected["data"][0]["meta"]["ftype"] = "Q9_K_M - 9 bpw"
    routes = api_app.state.endpoint_transport.routes
    routes[("GET", "/v1/models")] = (200, rejected)
    models = await _refresh_models(client, endpoint_id, headers)
    assert models[QWEN]["quantization_unrecognized"] is True
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    row.declared_quantization = "Q4_K_M"
    await session.commit()
    silent = json.loads(json.dumps(LLAMA_CPP_MODELS))
    del silent["data"][0]["meta"]["ftype"]
    routes[("GET", "/v1/models")] = (200, silent)
    routes[("GET", "/props")] = (503, {})

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization_unrecognized"] is True
    assert models[QWEN]["quantization"] is None


async def test_a_public_refresh_that_waited_on_the_lock_reads_the_committed_kind(
    isolated_engine, tmp_path
) -> None:
    """A public endpoint another refresh re-kinded and marked while this one waited is
    compared against the committed kind, so a silent report keeps the new mark."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    owner = f"public-kind-race-{uuid4().hex}"
    model_id = "test/model"
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        endpoint = ModelEndpoint(
            user_id=owner,
            label="Public kind race",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://models.example.test",
            status=EndpointStatus.CONNECTED,
            server_kind=ServerKind.LMSTUDIO,
            confirmed_server_kind=ServerKind.LMSTUDIO,
        )
        seed.add(endpoint)
        await seed.flush()
        endpoint_id = endpoint.endpoint_id
        seed.add(
            EndpointModel(
                endpoint_id=endpoint_id,
                model_id=model_id,
                display_name="Model",
                gateway_alias=gateway_alias(endpoint_id, model_id),
                seen_at=datetime.now(UTC),
            )
        )
        await seed.commit()
    store = LocalFileSecretStore(tmp_path / "secrets")
    settings = Settings(_env_file=None)
    target = ProbeTarget("http://127.0.0.1:9", "127.0.0.1")
    silent = ProbeResult(ServerKind.LLAMACPP, (ProbedModel(model_id, "Model"),), False)
    async with factory() as api:
        loaded = await api.scalar(
            sa.select(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint_id)
            .options(selectinload(ModelEndpoint.models))
        )
        async with factory() as first:
            await first.execute(
                sa.update(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .values(
                    server_kind=ServerKind.LLAMACPP,
                    confirmed_server_kind=ServerKind.LLAMACPP,
                )
            )
            await first.execute(
                sa.update(EndpointModel)
                .where(EndpointModel.endpoint_id == endpoint_id)
                .values(
                    quantization_unrecognized=True,
                    rejected_quantization_digest="d" * 64,
                )
            )
            await first.commit()

        await endpoints.refresh_endpoint(
            api,
            store,
            settings,
            None,
            loaded,
            prior_probe=(datetime.now(UTC), target, silent),
        )
        await api.commit()

    async with factory() as reader:
        marked = await reader.scalar(
            sa.select(EndpointModel.quantization_unrecognized).where(
                EndpointModel.endpoint_id == endpoint_id
            )
        )
    assert marked is True


async def test_a_studio_status_outage_reading_it_as_generic_keeps_the_stored_rejection(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """Every detector falls back to a generic read when its own route fails, so a
    silent catalog after a Studio `/v1/status` outage keeps the mark and declaration."""
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(
        client, api_app, headers, _with_quant("Q9_K_M")
    )
    models = await _refresh_models(client, endpoint_id, headers)
    alias = "unsloth/Qwen3.8-Flash-Next-GGUF"
    assert models[alias]["quantization_unrecognized"] is True
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == alias)
    )
    row.declared_quantization = "Q4_K_M"
    await session.commit()
    silent = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    for entry in silent["data"]:
        entry.pop("quant", None)
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (503, {}),
            ("GET", "/v1/models"): (200, silent),
            ("POST", "/v1/messages"): (400, {}),
        }
    )

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[alias]["quantization_unrecognized"] is True


async def test_a_rejected_report_on_a_certified_mlx_model_keeps_its_certificate(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """An mlx model is never refused for a rejected build, so the report changes
    nothing a certificate proves and it stands."""
    headers = as_user(users["contributor"])
    alias = "lmstudio-community/Qwen3.8-27B-MLX-4bit"
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    await _refresh_models(client, endpoint_id, headers)
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == alias)
    )
    row.judge_certified_at = datetime.now(UTC)
    await session.commit()
    stated = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    for entry in stated["data"]:
        if entry["id"] == alias:
            entry["quant"] = "4bit"
    api_app.state.endpoint_transport = _studio_server(stated)

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[alias]["judge_certified"] is True


async def test_a_studio_found_after_a_generic_fallback_does_not_inherit_the_mark(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A generic read between llama.cpp and Studio keeps llama.cpp's mark, but the
    kind judged against is the last confirmed one, so Studio starts without it."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    routes = api_app.state.endpoint_transport.routes
    rejected = json.loads(json.dumps(LLAMA_CPP_MODELS))
    rejected["data"][0]["meta"]["ftype"] = "Q9_K_M - 9 bpw"
    routes[("GET", "/v1/models")] = (200, rejected)
    models = await _refresh_models(client, endpoint_id, headers)
    assert models[QWEN]["quantization_unrecognized"] is True
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    row.declared_quantization = "Q4_K_M"
    await session.commit()
    routes[("GET", "/props")] = (503, {})
    models = await _refresh_models(client, endpoint_id, headers)
    assert models[QWEN]["quantization_unrecognized"] is True
    silent = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    silent["data"] = [{"id": QWEN}]
    api_app.state.endpoint_transport = _studio_server(silent)

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization_unrecognized"] is False
    assert models[QWEN]["quantization"] == "Q4_K_M"


async def test_a_new_server_kind_that_states_no_build_drops_the_old_servers_build(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A build llama.cpp stated is not the build Studio serves: once Studio answers
    without one, the owner's declaration is the model's build, not the stale one."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    stated = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    assert stated["quantization"] not in (None, "Q8_0")
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    row.declared_quantization = "Q8_0"
    await session.commit()
    silent = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    silent["data"] = [{"id": QWEN}]
    api_app.state.endpoint_transport = _studio_server(silent)

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization"] == "Q8_0"


async def test_a_new_server_kind_drops_the_old_build_of_a_model_it_no_longer_lists(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A model the new kind of server does not list keeps no build the old one stated,
    so the owner's declaration is its build."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _refresh_models(client, endpoint_id, headers)
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    assert row.quantization not in (None, "Q8_0")
    row.declared_quantization = "Q8_0"
    await session.commit()
    other = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    other["data"] = [{"id": "another/model"}]
    api_app.state.endpoint_transport = _studio_server(other)

    await _refresh_models(client, endpoint_id, headers)

    session.expire_all()
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    assert row.effective_quantization == "Q8_0"


async def test_a_route_edit_drops_the_old_servers_format_and_build(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """The next refresh cannot tell a new route's server from the old one, so the
    edit itself drops the stated format and build, keeping the owner's declaration."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _refresh_models(client, endpoint_id, headers)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .values(declared_quantization="Q8_0", model_format="gguf")
    )
    await session.commit()
    api_app.state.endpoint_resolver = FakeResolver(
        {"models.example.com": ("1.1.1.1",), "other.example.com": ("1.1.1.2",)}
    )
    silent = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    silent["data"] = [{"id": QWEN}]
    api_app.state.endpoint_transport = _studio_server(silent)

    edited = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://other.example.com"},
        headers=headers,
    )
    await _refresh_models(client, endpoint_id, headers)

    assert edited.status_code == 200, edited.text
    row = await session.scalar(
        sa.select(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .execution_options(populate_existing=True)
    )
    assert (row.model_format, row.quantization) == (None, None)
    assert row.effective_quantization == "Q8_0"


async def test_a_new_server_kind_ends_the_judge_certificate(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """Another kind of server is another server, so the old certificate ends even when
    it serves the same facts, states no build and the declaration keeps the build."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    studio = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    studio["data"] = [{"id": QWEN}]
    api_app.state.endpoint_transport = _studio_server(studio)
    await _refresh_models(client, endpoint_id, headers)
    # The row now holds exactly what Studio serves; only the confirmed kind differs.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
        .values(
            server_kind=ServerKind.LLAMACPP, confirmed_server_kind=ServerKind.LLAMACPP
        )
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .values(declared_quantization="Q8_0", judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    await _refresh_models(client, endpoint_id, headers)

    session.expire_all()
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    assert row.effective_quantization == "Q8_0"
    assert row.judge_certified_at is None


async def test_a_first_identified_kind_drops_facts_kept_before_kinds_were_confirmed(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A generic row the migration marked unvouched may hold another server's build, so
    the first identification drops it and its certificate; the declaration stands."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _refresh_models(client, endpoint_id, headers)
    # The state the unvouched-kind migration leaves on a legacy generic row.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
        .values(
            server_kind=ServerKind.OPENAI_COMPATIBLE,
            confirmed_server_kind=ServerKind.OPENAI_COMPATIBLE,
        )
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .values(declared_quantization="Q8_0", judge_certified_at=datetime.now(UTC))
    )
    await session.commit()
    studio = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    studio["data"] = [{"id": QWEN}]
    api_app.state.endpoint_transport = _studio_server(studio)

    await _refresh_models(client, endpoint_id, headers)

    session.expire_all()
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    assert (row.quantization, row.effective_quantization) == (None, "Q8_0")
    assert row.judge_certified_at is None


async def test_an_endpoint_only_read_as_generic_keeps_its_certificate_when_identified(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """llama.cpp read as generic while /props was down is the same server once
    identified, so its first identification keeps the certificate and the build."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    stated = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    # Every read so far was generic, so no kind was ever confirmed.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
        .values(server_kind=ServerKind.OPENAI_COMPATIBLE, confirmed_server_kind=None)
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    models = await _refresh_models(client, endpoint_id, headers)

    session.expire_all()
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    assert models[QWEN]["quantization"] == stated["quantization"]
    assert row.judge_certified_at is not None
