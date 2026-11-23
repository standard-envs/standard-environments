"""A first judge certificate committed during a Studio probe must survive its reply."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.services.endpoints import certify_endpoint_judge, endpoint_catalog
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role
from ge_worker.studio_admission import _refresh_lane_facts

_MODEL_ID = "unsloth/certificate-review"


class _HeldLiveStatus:
    """Hold changed live facts captured before the first certification."""

    def __init__(self) -> None:
        """Expose deterministic request and release barriers without polling."""
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method, url, **kwargs):
        """Return a real Studio status with a context differing from stored facts."""
        assert method == "GET" and url.endswith("/v1/status")
        body = {
            "active_model": _MODEL_ID,
            "model_identifier": _MODEL_ID,
            "loaded": [_MODEL_ID],
            "context_length": 8192,
            "native_context_length": 16384,
            "parallel_slots": 2,
            "is_gguf": True,
            "gguf_variant": "Q4_K_M",
            "llama_cpp_installed_tag": "b10909",
        }
        response = HttpResponse(200, json.dumps(body).encode())
        self.reached.set()
        await self.release.wait()
        return response


class _Resolver:
    """Retain actual public-address checks without using external DNS."""

    async def resolve(self, host):
        """Resolve only the fixture's endpoint."""
        assert host == "studio.example.com"
        return ("1.1.1.1",)


class _UnusedStore:
    """The endpoint has no upstream key, so credential reads would be a mistake."""

    async def get(self, ref):
        """Refuse an unexpected credential lookup."""
        raise AssertionError(f"unexpected secret read: {ref}")


class _PassingJudge:
    """Answer the real RewardKit-shaped certification request with valid output."""

    def __init__(self, alias):
        """Keep the expected alias and the actual grading-call count."""
        self.alias = alias
        self.calls = 0

    async def post(self, url, *, headers, json_body):
        """Exercise the production certification parser and schema check."""
        assert url.endswith("/v1/chat/completions")
        assert json_body["model"] == self.alias
        assert json_body["response_format"]["json_schema"]["strict"] is True
        self.calls += 1
        content = json.dumps({"verdict": "pass", "reason": "READY"})
        body = {"choices": [{"message": {"content": content}}]}
        return 200, json.dumps(body).encode()


async def test_first_certificate_survives_a_worker_reply_captured_before_it(
    isolated_engine,
) -> None:
    """A committed successful certification stays usable in the judge-only catalog."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    endpoint_id = uuid4()
    owner = f"certificate-review-owner-{uuid4().hex}"
    alias = f"sh-{uuid4().hex[:8]}-certificate"
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="Studio certificate race",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
                last_probe_at=datetime.now(UTC),
            )
        )
        await seed.flush()
        seed.add(
            EndpointModel(
                endpoint_id=endpoint_id,
                model_id=_MODEL_ID,
                display_name="Certificate review model",
                gateway_alias=alias,
                loaded=True,
                context_length=4096,
                training_context_length=16384,
                parallel_slots=2,
                quantization="Q4_K_M",
                judge_certified_at=None,
                seen_at=datetime.now(UTC),
            )
        )
        await seed.commit()

    transport = _HeldLiveStatus()

    async def worker_refresh():
        """Use the actual admission refresh and commit under its global gate."""
        async with factory() as worker:
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            await _refresh_lane_facts(
                worker,
                {endpoint_id},
                store=_UnusedStore(),
                settings=Settings(_env_file=None),
                resolver=_Resolver(),
                transport=transport,
            )
            await worker.commit()

    gateway_requests = []

    def gateway_reply(request):
        """Let the real proxy adapter mint and revoke the certification key."""
        gateway_requests.append(request.url.path)
        assert request.method == "POST"
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-review", "token_id": "tok-review"}
            )
        assert request.url.path == "/key/delete"
        return httpx.Response(200, json={})

    task = asyncio.create_task(worker_refresh())
    try:
        await asyncio.wait_for(transport.reached.wait(), 5)
        gateway_transport = httpx.MockTransport(gateway_reply)
        async with httpx.AsyncClient(transport=gateway_transport) as http:
            proxy = LiteLlmProxyClient(
                base_url="https://gateway.example", master_key="sk-master", http=http
            )
            judge = _PassingJudge(alias)
            async with factory() as certifier:
                endpoint = await certifier.scalar(
                    sa.select(ModelEndpoint)
                    .where(ModelEndpoint.endpoint_id == endpoint_id)
                    .options(
                        selectinload(ModelEndpoint.models),
                        selectinload(ModelEndpoint.slot),
                    )
                )
                assert endpoint is not None
                row, result = await certify_endpoint_judge(
                    certifier,
                    proxy,
                    endpoint,
                    gateway_alias_value=alias,
                    transport=judge,
                )
                assert result.passed and row.judge_certified_at is not None
                certificate = row.judge_certified_at
                reason = row.judge_certification_reason
                await certifier.commit()
            assert judge.calls == 1
        assert gateway_requests == ["/key/generate", "/key/delete"]
        async with factory() as before_publication:
            certified = await endpoint_catalog(
                before_publication, user_id=owner, judge_only=True
            )
            assert {model.provider_model_id for model in certified.models} == {alias}

        transport.release.set()
        await asyncio.wait_for(task, 5)
        async with factory() as reader:
            final = await reader.get(EndpointModel, (endpoint_id, _MODEL_ID))
            assert final is not None
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            assert endpoint is not None
            assert endpoint.studio_lane_refreshed_at is not None
            assert final.context_length == 4096
            assert final.judge_certified_at == certificate, (
                "a worker observation captured before successful certification "
                "cleared that newly committed certificate"
            )
            assert final.judge_certification_reason == reason
            catalog = await endpoint_catalog(reader, user_id=owner, judge_only=True)
            assert {model.provider_model_id for model in catalog.models} == {alias}
    finally:
        transport.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
