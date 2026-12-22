"""One materials list for every scrubber a job builds: worker and VM alike (414)."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from types import FrameType
from typing import Any
from uuid import uuid4

import pytest

from ge_cli_core.scrubber import (
    Scrubber,
    _forms_in,
    credential_shape_in,
    nested_secrets,
    scrub_materials,
    scrub_structure,
    shape_label,
)
from ge_core.gcp_batch.manifest import SecretPayload
from ge_core.models.credential import CredentialMaterial
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.runner import JobSpec, TeamRolePayload, TeamSeatPayload

_PADDING = ("log line without a secret in it " * 9_000)[: 256 * 1024]


def _opaque(count: int) -> list[str]:
    """*count* distinct secrets that share a long prefix, as a tokens array may."""
    return [f"opaque-{i:06d}-0123456789abcdefghij" for i in range(count)]


def _mark(secret: str) -> str:
    """The marker a scrubber leaves where it masks *secret*."""
    return f"[redacted:{shape_label(secret)}]"


def _calls(run: Callable[[], object], name: str) -> int:
    """How many C calls named *name* (`replace`, `update`) *run* makes, counted by a
    profile hook."""
    calls = 0

    def watch(frame: FrameType, event: str, arg: object) -> None:
        """Count one call named *name*."""
        nonlocal calls
        if event == "c_call" and getattr(arg, "__name__", "") == name:
            calls += 1

    previous = sys.getprofile()
    sys.setprofile(watch)
    try:
        run()
    finally:
        sys.setprofile(previous)
    return calls


class _CountedSecret(str):
    """A secret that counts each equality check made against it."""

    compared = 0

    def __eq__(self, other: object) -> bool:
        """Count the check, then compare as a string does."""
        type(self).compared += 1
        return str.__eq__(self, other)

    __hash__ = str.__hash__


class _CountedText(str):
    """A text that counts each call a scan of it can make."""

    scans = 0

    def __contains__(self, key: object, /) -> bool:
        """Count one membership test."""
        type(self).scans += 1
        return str.__contains__(self, str(key))

    def find(self, sub: str, *bounds: Any) -> int:
        """Count one search."""
        type(self).scans += 1
        return str.find(self, sub, *bounds)

    def count(self, sub: str, *bounds: Any) -> int:
        """Count one tally."""
        type(self).scans += 1
        return str.count(self, sub, *bounds)

    def __getitem__(self, key: Any, /) -> str:
        """Count one slice or index."""
        type(self).scans += 1
        return str.__getitem__(self, key)


def _scans(forms: int) -> int:
    """How many calls the prefilter makes on one text while it checks *forms* forms."""
    _CountedText.scans = 0
    _forms_in(_CountedText(_PADDING[:20_000]), _opaque(forms))
    return _CountedText.scans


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


def test_the_prefilter_scans_the_text_once_however_many_forms_it_checks() -> None:
    """Checking each form against the text would scan it once per form, so the scan
    count must not grow with the forms."""
    assert _scans(3_000) == _scans(6_000) > 0


def test_scrubbing_makes_one_pass_over_the_text_however_many_secrets_are_held() -> None:
    """A tokens array of thousands of values took one replace pass over the text each,
    so one artifact cost a second; the pass count must not grow with the secrets."""
    few, many = Scrubber(_opaque(3_000)), Scrubber(_opaque(6_000))

    passes = _calls(lambda: many(_PADDING), "replace")

    assert passes == _calls(lambda: few(_PADDING), "replace")
    assert passes < 100


@pytest.mark.parametrize(
    ("long", "short", "keyed"), [(800, 0, False), (1_200, 0, True), (750, 750, False)]
)
def test_the_text_is_keyed_only_past_a_thousand_forms_for_each_key_length(
    long: int, short: int, keyed: bool
) -> None:
    """The plain pass per form beats the keyed scan up to about a thousand forms, and a
    second key length is a second scan, so it takes a thousand more."""
    secrets = [*_opaque(long), *(f"short-{i:06d}" for i in range(short))]

    passes = _calls(lambda: Scrubber(secrets)(_PADDING), "replace")

    assert (passes < len(secrets) / 2) is keyed


def test_a_shared_prefix_is_read_once_however_often_the_text_holds_it() -> None:
    """Thousands of tokens that open alike (a JWT header) were all added to the held
    set again at every place the text printed that opening."""
    secrets = [f"shared-prefix-xx{i:06d}-0123456789abcdefghij" for i in range(3_000)]
    opening = "shared-prefix-xx "
    many = opening * 2_000 + _PADDING[:50_000]
    few = opening * 2 + _PADDING[: 50_000 + len(opening) * 1_998]

    assert len(few) == len(many)
    assert _calls(lambda: Scrubber(secrets)(many), "update") == _calls(
        lambda: Scrubber(secrets)(few), "update"
    )


def test_an_encoded_secret_is_masked_among_thousands_the_text_lacks() -> None:
    """A secret's JSON spelling of a non-ASCII letter is masked beside thousands of
    other secrets, as it is when it is the only one held."""
    secret = "pässwörd-0123456789abcdefghij"
    spelled = json.dumps(secret)[1:-1]
    text = f"{_PADDING[:500]}raw {secret} json {spelled} {_PADDING[500:]}"

    masked = Scrubber([secret, *_opaque(3_000)])(text)

    assert spelled != secret
    assert masked == (
        f"{_PADDING[:500]}raw {_mark(secret)} json {_mark(secret)} {_PADDING[500:]}"
    )


def test_a_secret_the_text_holds_is_masked_among_thousands_the_text_lacks() -> None:
    """Masking matches a scrubber holding only the secrets the text contains."""
    secrets = _opaque(3_000)
    held, inside = secrets[7], secrets[2_999]
    text = f"{_PADDING[:500]}printed {held} and x{inside}y {_PADDING[500:]}"

    masked = Scrubber(secrets)(text)

    assert held not in masked
    assert inside not in masked
    assert masked == Scrubber([held, inside])(text)


_TIE = ("qwerty123456ZXCV", "123456ZXCVbnmASD")
_LONG_LATER = ("abcdefgh12", "efgh12ijklmnopqr")
_PREFIX = ("token-abc123", "token-abc123XYZ789")
_OVERLAP_CASES = [
    # Equal-length secrets that overlap: the one registered first masks.
    (_TIE, "qwerty123456ZXCVbnmASD", f"{_mark(_TIE[0])}bnmASD"),
    ((_TIE[1], _TIE[0]), "qwerty123456ZXCVbnmASD", f"qwerty{_mark(_TIE[1])}"),
    # The longer secret starts later: it masks first, leaving the shorter one's start.
    (_LONG_LATER, "abcdefgh12ijklmnopqr", f"abcd{_mark(_LONG_LATER[1])}"),
    # One secret is the start of another: each copy takes its own whole marker.
    (
        _PREFIX,
        "token-abc123XYZ789 and token-abc123",
        f"{_mark(_PREFIX[1])} and {_mark(_PREFIX[0])}",
    ),
]


@pytest.mark.parametrize("extra", [0, 3_000])
@pytest.mark.parametrize(("secrets", "text", "expected"), _OVERLAP_CASES)
def test_overlapping_and_prefix_secrets_mask_the_same_whatever_their_number(
    secrets: tuple[str, ...], text: str, expected: str, extra: int
) -> None:
    """Secrets mask longest first, then in registration order, whether a handful are
    held or thousands, where the text is read in one pass."""
    scrubber = Scrubber([*secrets, *_opaque(extra)])

    assert scrubber(f"{_PADDING}{text}") == f"{_PADDING}{expected}"


@pytest.mark.parametrize(
    "key", ["token", "tokens", "tokenValue", "token_value", "access_token"]
)
def test_nested_secrets_reads_every_token_named_credential_key_of_a_sign_in_file(
    key: str,
) -> None:
    """A sign-in file may call its token field plain `token`, which the sensitive-key
    policy alone does not name, so any such key is read but a safe `token_*` one."""
    token = "opaque-meta-token-0123456789abcdefghijklmnop"
    blob = json.dumps({"providers": {"meta": {key: token, "token_type": "Bearer"}}})

    assert nested_secrets(blob) == [token]


def test_nested_secrets_skips_a_token_expiry_that_holds_no_secret() -> None:
    """A timestamp under `token_expiry` is no credential, so a log that prints it stays
    whole while the sign-in's own token beside it is still masked."""
    value = "2026-11-23T10:00:00.123456Z"
    token = "opaque-meta-token-0123456789abcdefghijklmnop"
    blob = json.dumps(
        {"providers": {"meta": {"token_expiry": value, "access_token": token}}}
    )

    secrets = nested_secrets(blob)

    assert secrets == [token]
    assert Scrubber(secrets)(f"POST {value} with {token}") == (
        f"POST {value} with {_mark(token)}"
    )


@pytest.mark.parametrize("key", ["token_uri", "tokenUrl", "token_endpoint"])
@pytest.mark.parametrize(
    "value",
    [
        "https://oauth2.googleapis.com/token",
        "https://[2001:db8::1]:8443/oauth2/token",
        "https://bücher.example/oauth2/token",
        "https://auth.example.com/token/opaque-meta-token-0123456789abcdefghij",
        "https://user:opaque-pass-0123456789abcdef@auth.example.com/token",
        "https://opaque-user-0123456789abcdefghij@auth.example.com/token",
        "https://auth.example.com/token?key=opaque-key-0123456789abcdefghij",
        "https://auth.example.com/token#opaque-fragment-0123456789abcdefghij",
        "https://[auth.example.com/token-opaque-0123456789abcdefghij",
        "https://user＠auth.example.com/token-opaque-0123456789abcdefghij",
    ],
)
def test_nested_secrets_reads_a_token_url_of_any_shape(key: str, value: str) -> None:
    """A token URL is masked whatever it holds, a plain endpoint too, as a key may sit
    in its path, user, password, query, fragment or host."""
    blob = json.dumps({"providers": {"meta": {key: value}}})

    secrets = nested_secrets(blob)

    assert secrets == [value]
    assert Scrubber(secrets)(f"POST {value}") == f"POST {_mark(value)}"


def test_secrets_opening_alike_are_each_masked_among_thousands() -> None:
    """Two secrets that share their first characters are both masked, so the prefilter
    keeps every form a shared opening selects, not one."""
    first = "shared-prefix-xx000001-0123456789abcdefghij"
    second = "shared-prefix-xx000002-0123456789abcdefghij"
    text = f"{_PADDING[:500]}{first} then {second} and {first}{_PADDING[500:]}"

    masked = Scrubber([first, second, *_opaque(3_000)])(text)

    assert masked == (
        f"{_PADDING[:500]}{_mark(first)} then {_mark(second)} and {_mark(first)}"
        f"{_PADDING[500:]}"
    )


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


def test_scrub_materials_collects_opaque_task_secrets_and_nested_tokens() -> None:
    """Task secrets matching the length/variety floor are masked even with no prefix."""
    opaque = "my-custom-opaque-9z8y7x6w"
    nested = "inner-opaque-token-4d5e6f7g"
    assert credential_shape_in(opaque) is None
    assert credential_shape_in(nested) is None
    blob = json.dumps({"access_token": nested, "label": "ok"})
    task_secrets = {
        "OPAQUE_SECRET": opaque,
        "JSON_SECRET": blob,
        "TOO_SHORT": "short",
        "TOO_UNIFORM": "aaaaaaaa",
    }
    payload = SecretPayload(task_secrets=task_secrets)
    spec = JobSpec(job_id=uuid4(), harbor_job_config={}, task_secrets=task_secrets)

    for carrier in (payload, spec):
        materials = scrub_materials(carrier)
        assert materials == [opaque, blob, nested]
        scrubbed = Scrubber(materials)(
            f"leaked {opaque} and {nested} beside short aaaaaaaa"
        )
        assert opaque not in scrubbed
        assert nested not in scrubbed
        assert "[redacted:credential]" in scrubbed
        assert "beside short aaaaaaaa" in scrubbed


def test_team_materials_mask_nested_output_and_errors() -> None:
    """Mask the shared login, seat grants and independent judge after transport."""
    login, virtual, proxy, judge = _opaque(4)
    blob = json.dumps({"tokens": {"access_token": login}})
    shared = TeamSeatPayload(
        credential=CredentialMaterial(env={"CODEX_AUTH_JSON": blob})
    )
    roles = TeamRolePayload(
        job_id=uuid4(),
        schema_version=1,
        contract_digest="sha256:" + "b" * 64,
        seats={
            "lead": shared,
            "later": shared,
            "paid": TeamSeatPayload(
                gateway_runtime=GatewayRuntime(
                    key=virtual, base_url="https://gw.example"
                )
            ),
            "writer": TeamSeatPayload(
                credential=CredentialMaterial(env={"OPENAI_API_KEY": proxy})
            ),
        },
    )
    verifier = CredentialMaterial(env={"ANTHROPIC_API_KEY": judge})
    spec = JobSpec(
        job_id=roles.job_id,
        harbor_job_config={},
        team_roles=roles,
        judge_credential=verifier,
    )
    payload = SecretPayload(team_roles=roles, judge_credential=verifier)
    for carrier in (spec, SecretPayload.model_validate_json(payload.model_dump_json())):
        materials = scrub_materials(carrier)
        assert sorted(materials) == sorted([blob, login, virtual, proxy, judge])
        scrub = Scrubber(materials)
        output = {"steps": [{virtual: [login, proxy]}, {"message": judge}], "count": 4}
        masked = scrub_structure(output, scrub)
        assert masked["count"] == 4
        assert json.dumps(masked).count("[redacted:") == 4
        for secret in (login, virtual, proxy, judge):
            assert secret not in json.dumps(masked)
            assert secret not in scrub(str(RuntimeError(f"launch failed for {secret}")))
