"""Every API writer of worker facts or their source commits the same fence."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.db.tables.endpoints import RelaySlot
from ge_api.services.endpoints import (
    certify_endpoint_judge,
    declare_model_quantization,
    set_model_sampling,
    update_endpoint,
)
from ge_api.services.relay_plugin import decide
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role
from ge_core.relay.plugin_protocol import PluginOp, PluginRequest


class _PublicResolver:
    """Keep real target validation independent of external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Resolve only the seeded Studio server to a public address."""
        assert host == "studio.example.com"
        return ("1.1.1.1",)


class _PassingJudge:
    """Answer the actual certification parser with a schema-valid verdict."""

    def __init__(self, alias: str) -> None:
        """Track actual grading requests independently of the stored certificate."""
        self.alias = alias
        self.calls = 0

    async def post(self, url, *, headers, json_body):
        """Serve the real RewardKit-shaped request through its expected alias."""
        assert url.endswith("/v1/chat/completions")
        assert json_body["model"] == self.alias
        assert json_body["response_format"]["json_schema"]["strict"] is True
        self.calls += 1
        verdict = json.dumps({"verdict": "pass", "reason": "READY"})
        return 200, json.dumps(
            {"choices": [{"message": {"content": verdict}}]}
        ).encode()


async def _committed_fence(factory, endpoint_id):
    """Observe the persisted generation and stamp from an independent connection."""
    async with factory() as reader:
        return (
            await reader.execute(
                sa.select(
                    ModelEndpoint.studio_loaded_facts_version,
                    ModelEndpoint.studio_lane_refreshed_at,
                ).where(ModelEndpoint.endpoint_id == endpoint_id)
            )
        ).one()


@pytest.mark.parametrize(
    "writer",
    ["route-url", "route-key", "certify", "declare", "sampling", "relay-rebind"],
)
async def test_api_writer_commits_its_mutation_with_lane_fence(
    isolated_engine, tmp_path, writer: str
) -> None:
    """Each real mutation atomically invalidates an earlier worker observation."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    endpoint_id = uuid4()
    owner = f"writer-fence-owner-{uuid4().hex}"
    model_id = "test/writer-fence.gguf"
    alias = f"sh-{endpoint_id.hex[:8]}-writer-q4-k-m"
    stamp = datetime.now(UTC)
    generation = 41
    store = LocalFileSecretStore(tmp_path / "secrets")
    settings = Settings(_env_file=None)
    old_key_ref = await store.put("lm-studio-token-old-123456789")
    connector_token = "writer-fence-connector-token"
    connector_ref = await store.put(connector_token)
    relay = writer == "relay-rebind"
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="Studio writer fence",
                access=EndpointAccess.RELAY if relay else EndpointAccess.PUBLIC_URL,
                public_url=None if relay else "https://studio.example.com",
                upstream_key_secret_ref=old_key_ref,
                connector_secret_ref=connector_ref if relay else None,
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
                last_seen_at=stamp,
                last_probe_at=stamp,
                relay_run_id="old-run" if relay else None,
                studio_lane_refreshed_at=stamp,
                studio_loaded_facts_version=generation,
            )
        )
        await seed.flush()
        seed.add(
            EndpointModel(
                endpoint_id=endpoint_id,
                model_id=model_id,
                display_name="Writer fence model",
                gateway_alias=alias,
                loaded=True,
                context_length=4096,
                training_context_length=16384,
                parallel_slots=2,
                model_format="gguf",
                quantization=None if writer == "declare" else "Q4_K_M",
                declared_quantization="Q4_K_M" if writer == "declare" else None,
                judge_certified_at=None if writer == "certify" else stamp,
                judge_certification_reason=None if writer == "certify" else "READY",
                seen_at=stamp,
            )
        )
        if relay:
            seed.add(RelaySlot(port=23000, endpoint_id=endpoint_id, assigned_at=stamp))
        await seed.commit()
    assert await _committed_fence(factory, endpoint_id) == (generation, stamp)

    gateway_requests = []

    def gateway_reply(request: httpx.Request) -> httpx.Response:
        """Let the real proxy adapter mint/revoke keys and register sampling."""
        assert request.method == "POST"
        gateway_requests.append((request.url.path, json.loads(request.content)))
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-review", "token_id": "tok-review"}
            )
        assert request.url.path in {"/key/delete", "/model/update"}
        return httpx.Response(200, json={})

    judge = _PassingJudge(alias)
    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway_reply)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.example", master_key="sk-master", http=http
        )
        async with factory() as api:
            endpoint = await api.scalar(
                sa.select(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .options(
                    selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
                )
            )
            assert endpoint is not None
            if writer in {"route-url", "route-key"}:
                _, old_ref, changed = await update_endpoint(
                    api,
                    store,
                    settings,
                    endpoint=endpoint,
                    public_url="https://new-studio.example.com"
                    if writer == "route-url"
                    else None,
                    upstream_api_key="lm-studio-token-new-987654321"
                    if writer == "route-key"
                    else None,
                )
                assert changed
                assert old_ref == (old_key_ref if writer == "route-key" else None)
            elif writer == "certify":
                _, result = await certify_endpoint_judge(
                    api, proxy, endpoint, gateway_alias_value=alias, transport=judge
                )
                assert result.passed
            elif writer == "declare":
                await declare_model_quantization(
                    api, endpoint, gateway_alias=alias, value="Q8_0"
                )
            elif writer == "sampling":
                await set_model_sampling(
                    api,
                    store,
                    settings,
                    proxy,
                    endpoint,
                    gateway_alias=alias,
                    sampling={"temperature": 0.6},
                    resolver=_PublicResolver(),
                )
            else:
                verdict = await decide(
                    api,
                    store,
                    PluginRequest(
                        op=PluginOp.NEW_PROXY,
                        content={
                            "user": {
                                "user": endpoint_id.hex[:8],
                                "metas": {"token": connector_token},
                                "run_id": "replacement-run",
                            },
                            "proxy_name": "models",
                            "proxy_type": "tcp",
                            "remote_port": 23000,
                        },
                    ),
                )
                assert verdict.reject is False
            assert await _committed_fence(factory, endpoint_id) == (generation, stamp)
            await api.commit()

    assert await _committed_fence(factory, endpoint_id) == (generation + 1, stamp)
    async with factory() as reader:
        endpoint = await reader.get(ModelEndpoint, endpoint_id)
        model = await reader.get(EndpointModel, (endpoint_id, model_id))
        assert endpoint is not None and model is not None
        assert model.loaded is True and model.context_length == 4096
        if writer == "route-url":
            assert endpoint.public_url == "https://new-studio.example.com"
            assert model.judge_certified_at is None
        elif writer == "route-key":
            assert endpoint.upstream_key_secret_ref != old_key_ref
            assert await store.get(endpoint.upstream_key_secret_ref) == (
                "lm-studio-token-new-987654321"
            )
            assert model.judge_certified_at is None
        elif writer == "certify":
            assert model.judge_certified_at is not None
            assert model.judge_certification_reason == (
                "exact RewardKit-shaped structured output parsed"
            )
            assert judge.calls == 1
            assert [path for path, _body in gateway_requests] == [
                "/key/generate",
                "/key/delete",
            ]
        elif writer == "declare":
            assert model.declared_quantization == "Q8_0"
            assert model.judge_certified_at is None
        elif writer == "sampling":
            assert model.sampling == {"temperature": 0.6}
            assert model.judge_certified_at is None
            ((path, body),) = gateway_requests
            assert path == "/model/update"
            assert body["litellm_params"]["temperature"] == 0.6
        else:
            assert endpoint.status is EndpointStatus.CONNECTED
            assert endpoint.relay_run_id == "replacement-run"
            assert endpoint.last_probe_at is None
            assert endpoint.connector_secret_ref == connector_ref
