"""One materials list for every scrubber a job builds: worker and VM alike (414)."""

from __future__ import annotations

import json

import pytest

from ge_core.gcp_batch.manifest import SecretPayload
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.scrubber import Scrubber, nested_secrets, scrub_materials


class _CountedSecret(str):
    """A secret that counts each equality check made against it."""

    compared = 0

    def __eq__(self, other: object) -> bool:
        """Count the check, then compare as a string does."""
        type(self).compared += 1
        return str.__eq__(self, other)

    __hash__ = str.__hash__


def test_building_a_scrubber_does_not_compare_each_secret_with_every_other() -> None:
    """A credential with thousands of nested values built a scrubber in quadratic time
    (each new secret was compared with all held), so a build checks one by hash."""
    _CountedSecret.compared = 0
    secrets = [
        _CountedSecret(f"opaque-{i:06d}-0123456789abcdefghij") for i in range(1_500)
    ]

    scrubber = Scrubber(secrets)

    assert len(scrubber) == len(secrets)
    assert _CountedSecret.compared < len(secrets)


@pytest.mark.parametrize(
    "key", ["token", "tokens", "tokenValue", "token_value", "access_token"]
)
def test_nested_secrets_reads_every_token_named_key_of_a_sign_in_file(key: str) -> None:
    """A sign-in file may call its token field plain `token`, which the sensitive-key
    policy alone does not name, so any key holding "token" is read."""
    token = "opaque-meta-token-0123456789abcdefghijklmnop"
    blob = json.dumps({"providers": {"meta": {key: token, "token_type": "Bearer"}}})

    assert nested_secrets(blob) == [token]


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


def test_scrub_materials_collects_the_tokens_inside_a_sign_in_file() -> None:
    """A task that prints one bare token out of the sign-in file is masked too, even
    when the token has no known prefix or JWT shape for the scrubber to match."""
    token = "opaque-meta-token-0123456789abcdefghijklmnop"
    blob = json.dumps(
        {
            "providers": {
                "meta": {
                    "mechanism": "oauth",
                    "access_token": token,
                    "expires_at": 1893456000,
                }
            }
        }
    )
    payload = SecretPayload(
        credential=CredentialMaterial(
            env={"MUSE_AUTH_JSON": blob}, source=CredentialSource.BYO_OAUTH
        )
    )

    materials = scrub_materials(payload)

    assert materials == [blob, token]
    scrubbed = Scrubber(materials)(f"printed: {token}")
    assert token not in scrubbed


def test_scrub_materials_reads_a_too_deeply_nested_sign_in_file_as_one_value() -> None:
    """A sign-in file nested past the parser's limit is masked whole, never a crash."""
    blob = "[" * 5_000 + '"opaque-token-0123456789abcdefghijklmnop"' + "]" * 5_000
    payload = SecretPayload(
        credential=CredentialMaterial(
            env={"MUSE_AUTH_JSON": blob}, source=CredentialSource.BYO_OAUTH
        )
    )

    materials = scrub_materials(payload)

    assert materials == [blob]
    assert blob not in Scrubber(materials)(f"printed: {blob}")


def test_a_sign_in_token_that_is_deeply_nested_json_is_masked_not_a_crash() -> None:
    """A token string nested past the parser's limit still builds a scrubber that masks
    it, where the phase's own setup would otherwise abort on the parse."""
    nested = "[" * 5_000 + '"opaque-token-0123456789abcdefghijklmnop"' + "]" * 5_000
    blob = json.dumps(
        {"providers": {"meta": {"mechanism": "oauth", "access_token": nested}}}
    )
    payload = SecretPayload(
        credential=CredentialMaterial(
            env={"MUSE_AUTH_JSON": blob}, source=CredentialSource.BYO_OAUTH
        )
    )

    materials = scrub_materials(payload)

    assert materials == [blob, nested]
    assert nested not in Scrubber(materials)(f"printed: {nested}")


def test_scrub_materials_is_empty_for_a_credential_less_phase() -> None:
    assert scrub_materials(SecretPayload()) == []
    assert scrub_materials(SecretPayload(litellm_key="short")) == []
