"""Vault the principal's OAuth token through the platform's own credential path.

Reads the file IN PROCESS and POSTs it to /settings/credentials. The value is
never echoed, exported, written to another file, or used as a shell argument.
Only status code and metadata are printed.
"""

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

API = "http://127.0.0.1:8125"
USER = "dev-admin"
TOKEN_PATH = Path("/Users/djb/.gemini/oauth_creds.json")


def post(path: str, payload: dict) -> tuple[int, dict | str]:
    request = urllib.request.Request(
        f"{API}{path}",
        data=json.dumps(payload).encode(),
        headers={"content-type": "application/json", "X-Dev-User": USER},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


secret = TOKEN_PATH.read_text()
status, body = post(
    "/settings/credentials",
    {
        "provider": "antigravity",
        "kind": "oauth_subscription",
        "label": "principal antigravity (existing gemini oauth file)",
        "secret": secret,
    },
)
del secret

print(f"status={status}")
if status == 201:
    print(f"credential_id={body['credential_id']}")
    print(f"provider={body['provider']} kind={body['kind']} health={body.get('health')}")
else:
    detail = body.get("detail") if isinstance(body, dict) else body
    print(f"detail={detail}")
    sys.exit(1)
