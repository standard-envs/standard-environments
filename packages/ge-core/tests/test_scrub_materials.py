"""One materials list for every scrubber a job builds: worker and VM alike (414)."""

from __future__ import annotations

from ge_core.gcp_batch.manifest import SecretPayload
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.scrubber import Scrubber, scrub_materials


def test_scrub_materials_collects_every_credential_shaped_value() -> None:
    payload = SecretPayload(
        credential=CredentialMaterial(
            env={
                "OPENAI_API_KEY": "sk-agent-0123456789abcdefghijklmnop",
                "HOME": "/root",
            },
            source=CredentialSource.BYO_API_KEY,
        ),
        judge_credential=CredentialMaterial(
            env={"ANTHROPIC_API_KEY": "sk-ant-judge-0123456789abcdefghijklmnop"},
            source=CredentialSource.BYO_API_KEY,
        ),
        litellm_key="sk-litellm-0123456789abcdefghijklmnop",
        gateway_runtime=GatewayRuntime(
            key="sk-gateway-0123456789abcdefghijklmnop", base_url="https://gw.example"
        ),
    )

    materials = scrub_materials(payload)

    assert materials == [
        "sk-agent-0123456789abcdefghijklmnop",
        "sk-ant-judge-0123456789abcdefghijklmnop",
        "sk-gateway-0123456789abcdefghijklmnop",
        "sk-litellm-0123456789abcdefghijklmnop",
    ]
    scrubbed = Scrubber(materials)(
        "Authorization: Bearer sk-agent-0123456789abcdefghijklmnop at /root"
    )
    assert "sk-agent" not in scrubbed
    assert "/root" in scrubbed


def test_scrub_materials_collects_the_graders_own_gateway_key() -> None:
    """The judge's gateway key in the Batch secret payload is scrubbed from outputs."""
    payload = SecretPayload(
        judge_gateway_runtime=GatewayRuntime(
            key="sk-judge-gw-0123456789abcdefghijklmnop", base_url="https://gw.example"
        )
    )

    assert scrub_materials(payload) == ["sk-judge-gw-0123456789abcdefghijklmnop"]


def test_scrub_materials_is_empty_for_a_credential_less_phase() -> None:
    assert scrub_materials(SecretPayload()) == []
    assert scrub_materials(SecretPayload(litellm_key="short")) == []
