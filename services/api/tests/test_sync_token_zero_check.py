"""Zero checks the API's sync token itself (`services/zero/src/token.ts`), so it must
accept the token the API mints and refuse one differing in any checked part."""

import hashlib
import hmac
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest
from jwt.utils import base64url_encode

from ge_api.services import signed_tokens
from ge_api.services.sync_reads import TOKEN_AUDIENCE, TOKEN_SECONDS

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
def test_zero_reads_the_account_of_a_token_the_api_minted(route, account) -> None:
    """Zero names the account of a token the API issued, and refuses one under another
    secret, audience, issuer or algorithm, an expired one, and one missing a claim."""
    header = f"Bearer {_token(route)}"

    assert _zero_subject(header) == account


def test_zero_refuses_a_token_under_another_scheme() -> None:
    """Only a `Bearer` header names an account."""
    header = f"Basic {_token('issued')}"

    assert _zero_subject(header) is None
