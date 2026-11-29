"""Zero checks the API's sync token itself (`services/zero/src/token.ts`), so it must
accept exactly the tokens `sync_reads.token_subject` accepts."""

import hashlib
import hmac
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest
from fastapi import HTTPException
from jwt.utils import base64url_encode
from pydantic import SecretStr

from ge_api.services import signed_tokens
from ge_api.services.sync_reads import TOKEN_AUDIENCE, TOKEN_SECONDS, token_subject
from ge_api.settings import ApiSettings

ZERO = Path(__file__).resolve().parents[3] / "services" / "zero"
SECRET = "s" * 32
OTHER_SECRET = "o" * 32
ACCOUNT = "user_01PARITY"
#: Tokens with a good signature that differ from the API's in one claim.
CLAIM_ROUTES = ("another issuer", "no iat", "no jti", "no sub")
CHECK = (
    "import {tokenSubject} from './src/token.ts';"
    "const [header, secret] = process.argv.slice(1);"
    "console.log(JSON.stringify(tokenSubject(header, secret) ?? null));"
)


def _zero_subject(header: str) -> str | None:
    """The account Zero's own check reads from *header* under `SECRET`, or None."""
    command = ["node", "--experimental-strip-types", "--input-type=module", "-e"]
    done = subprocess.run(
        [*command, CHECK, header, SECRET],
        cwd=ZERO,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


def _api_subject(header: str) -> str | None:
    """The account the API's check reads from *header* under `SECRET`, or None."""
    settings = ApiSettings(zero_enabled=True, zero_signing_secret=SecretStr(SECRET))
    try:
        return token_subject(header, settings)
    except HTTPException:
        return None


def _signed(route: str) -> str:
    """A token signed with `SECRET` and unexpired, with another issuer or without the
    claim *route* names: the cases only a claim check refuses."""
    now = datetime.now(UTC)
    claims = {
        "sub": ACCOUNT,
        "aud": TOKEN_AUDIENCE,
        "iss": signed_tokens.ISSUER,
        "iat": now,
        "exp": now + timedelta(seconds=TOKEN_SECONDS),
        "jti": "parity",
    }
    if route == "another issuer":
        claims["iss"] = "ge-other"
    else:
        del claims[route.removeprefix("no ")]
    return jwt.encode(claims, SECRET, algorithm="HS256")


def _relabelled() -> str:
    """An issued token's claims under a header naming HS384, signed with HMAC-SHA256
    over that header: the case only the algorithm check refuses."""
    body = _token("issued").split(".")[1]
    head = base64url_encode(json.dumps({"alg": "HS384", "typ": "JWT"}).encode())
    signed = f"{head.decode()}.{body}"
    mac = hmac.new(SECRET.encode(), signed.encode(), hashlib.sha256).digest()
    return f"{signed}.{base64url_encode(mac).decode()}"


def _token(route: str) -> str:
    """A token the API would mint for `ACCOUNT`, or one differing as *route* names."""
    if route == "another algorithm":
        return _relabelled()
    if route in CLAIM_ROUTES:
        return _signed(route)
    if route == "no expiry":
        return signed_tokens.mint_without_expiry(ACCOUNT, TOKEN_AUDIENCE, SECRET, {})
    audience = "ge-blog-draft" if route == "another audience" else TOKEN_AUDIENCE
    seconds = -1 if route == "expired" else TOKEN_SECONDS
    key = OTHER_SECRET if route == "another secret" else SECRET
    return str(signed_tokens.mint(ACCOUNT, audience, seconds, key)["token"])


@pytest.mark.parametrize(
    ("route", "account"),
    [
        ("issued", ACCOUNT),
        ("another secret", None),
        ("another audience", None),
        ("expired", None),
        ("no expiry", None),
        ("another algorithm", None),
        *((route, None) for route in CLAIM_ROUTES),
    ],
)
def test_zero_reads_the_account_the_api_reads_from_a_token(route, account) -> None:
    """Zero names the account of a token the API issued, and refuses each token the
    API refuses: another secret, audience, issuer or algorithm, expired, or no claim."""
    header = f"Bearer {_token(route)}"

    assert _api_subject(header) == account
    assert _zero_subject(header) == account


def test_zero_refuses_a_token_under_another_scheme() -> None:
    """Only a `Bearer` header names an account, as the API's check has it."""
    header = f"Basic {_token('issued')}"

    assert _api_subject(header) is None
    assert _zero_subject(header) is None
