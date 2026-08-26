"""Vault the OpenRouter key through the platform, in process, never echoed."""

import json
import urllib.error
import urllib.request
from pathlib import Path

API = "http://127.0.0.1:8125"
USER = "dev-admin"

secret = None
for line in Path("/Users/djb/Projects/general-environments/.env").read_text().splitlines():
    if line.startswith("OPENROUTER_API_KEY="):
        secret = line.split("=", 1)[1].strip().strip("'\"")
        break
assert secret, "OPENROUTER_API_KEY not found"

request = urllib.request.Request(
    f"{API}/settings/credentials",
    data=json.dumps(
        {
            "provider": "openrouter",
            "kind": "api_key",
            "label": "agy-e2e openrouter",
            "secret": secret,
        }
    ).encode(),
    headers={"content-type": "application/json", "X-Dev-User": USER},
    method="POST",
)
del secret
try:
    with urllib.request.urlopen(request) as response:
        body = json.loads(response.read())
        print(f"status={response.status} credential_id={body['credential_id']}")
except urllib.error.HTTPError as exc:
    print(f"status={exc.code} detail={exc.read().decode()[:300]}")
