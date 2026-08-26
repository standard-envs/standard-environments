"""Vault a credential read from stdin. The secret never touches a file or argv.

Prints status, credential id, and health only -- never the secret, never any
field of it.
"""

import json
import sys
import urllib.error
import urllib.request

API = "http://127.0.0.1:8125"
USER = "dev-admin"

secret = sys.stdin.read()
if not secret.strip():
    print("status=none stdin was empty")
    raise SystemExit(2)

request = urllib.request.Request(
    f"{API}/settings/credentials",
    data=json.dumps(
        {
            "provider": "antigravity",
            "kind": "oauth_subscription",
            "label": "principal antigravity (beast)",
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
        print(f"status={response.status}")
        print(f"credential_id={body['credential_id']}")
        print(f"provider={body['provider']} kind={body['kind']}")
        print(f"health={body.get('health')} usable={body.get('usable')}")
        print(f"expires_at={body.get('expires_at')}")
except urllib.error.HTTPError as exc:
    detail = exc.read().decode()
    print(f"status={exc.code}")
    print(f"detail={detail[:400]}")
    raise SystemExit(1) from None
