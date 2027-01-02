"""Upload verified State Pack snapshots through owner-scoped staging targets."""

from __future__ import annotations

import json
import re
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx

from ge_cli import _push

_STORAGE = "storage.googleapis.com"
_REVISION = re.compile("[0-9a-f]{64}")
_CONFLICTS = {
    "request_conflict",
    "artifact_conflict",
    "artifact_unavailable",
    "artifact_in_use",
    "upload_expired",
}


def receipt_revision(receipt: object, pack_id: str, expected: str | None = None) -> str:
    """Require a receipt for the requested pack and any known session revision."""
    if (
        not isinstance(receipt, dict)
        or receipt.get("section") != "state-packs"
        or receipt.get("id") != pack_id
        or not isinstance(revision := receipt.get("revision"), str)
        or not _REVISION.fullmatch(revision)
        or (expected is not None and revision != expected)
    ):
        raise _push.PushRefused("invalid State Pack receipt")
    return revision


class _Incomplete(_push.PushRefused):
    """Finalize requested another transfer for the specified missing digests."""

    def __init__(self, needed: object) -> None:
        """Keep the missing list separate from printable error text."""
        super().__init__("State Pack upload incomplete")
        self.needed = needed


def _post(client: httpx.Client, login: _push.Login, path: str, body: bytes) -> dict:
    """Replay a lost control request once with the same IDs and original bytes."""
    url = login.url + path
    headers = {**login.headers, "Content-Type": "application/json"}
    try:
        response = client.post(url, headers=headers, content=body)
    except httpx.TransportError:
        response = None
    if response is None or response.status_code >= 500:
        try:
            response = client.post(url, headers=headers, content=body)
        except httpx.HTTPError:
            raise _push.PushRefused("State Pack upload lost connection") from None
    status = response.status_code
    try:
        data = response.json()
    except ValueError:
        data = None
    if status == 200 and isinstance(data, dict):
        return data
    if status in (404, 405, 503):
        raise _push.PushRefused(f"Direct State Pack upload unavailable ({status})")
    if status == 409 and isinstance(data, dict):
        detail = data.get("detail")
        if isinstance(detail, dict) and detail.get("error") == "upload_incomplete":
            raise _Incomplete(detail.get("needed"))
        if isinstance(detail, str) and detail in _CONFLICTS:
            raise _push.PushRefused(f"State Pack upload refused ({detail})")
    raise _push.PushRefused(f"State Pack upload refused ({status})")


def _needed(rows: object, blobs: dict[str, Path]) -> dict[str, int]:
    """Bind requested digests and lengths to files in this private snapshot."""
    if not isinstance(rows, list):
        raise _push.PushRefused("invalid State Pack digest list")
    needed = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(digest := row.get("sha256"), str)
            or digest not in blobs
            or type(row.get("bytes")) is not int
            or row["bytes"] != blobs[digest].stat().st_size
        ):
            raise _push.PushRefused("unexpected State Pack digest or size")
        needed[digest] = row["bytes"]
    return needed


def _put(target: dict, uid: str, digest: str, size: int, path: Path) -> bool:
    """Return false for expired targets. Finalize settles ambiguous transfers."""
    headers = {
        "Content-Type": "application/octet-stream",
        "x-goog-content-length-range": f"{size},{size}",
        "x-goog-if-generation-match": "0",
    }
    url = target.get("url")
    if (
        target.get("method") != "PUT"
        or target.get("sha256") != digest
        or type(target.get("bytes")) is not int
        or target["bytes"] != size
        or target.get("headers") != headers
        or not isinstance(url, str)
        or not re.fullmatch(
            rf"https://{re.escape(_STORAGE)}/[a-z0-9][a-z0-9._-]*/state-pack-uploads/"
            rf"t2s_[0-9a-f]{{32}}/{uid}/{digest}\?[!-~]+",
            url,
        )
        or "#" in url
    ):
        raise _push.PushRefused("invalid State Pack upload target")
    try:
        expires = datetime.fromisoformat(target["expires_at"])
        if expires <= datetime.now(UTC):
            return False
    except (KeyError, TypeError, ValueError):
        raise _push.PushRefused("invalid upload target expiry") from None

    headers["Content-Length"] = str(size)
    headers["Accept-Encoding"] = "identity"
    with (
        path.open("rb") as source,
        _push._Client(timeout=_push._TIMEOUT, follow_redirects=False) as client,
    ):
        try:
            request = client.build_request("PUT", url, content=source, headers=headers)
            # Use the pinned HTTPX client's proxy selection without Client.send,
            # which logs the full signed URL even with redirects disabled.
            transport = client._transport_for_url(request.url)
            with closing(transport.handle_request(request)) as response:
                status = response.status_code
                if status == 403:
                    if expires <= datetime.now(UTC):
                        return False
                    # Storage may see expiry before the local clock does.
                    error = next(response.iter_raw(_push._LIST_BYTES), b"")
                    if re.search(
                        rb"<Code>(ExpiredToken|RequestExpired|ExpiredSignature)</Code>"
                        rb"|<(Details|Message)>(Request|Signature) (has )?expired\b",
                        error,
                    ):
                        return False
        except httpx.TransportError:
            return True
        except (httpx.HTTPError, httpx.InvalidURL):
            raise _push.PushRefused("Storage refused State Pack upload") from None
    if status in (200, 201, 408, 412, 429) or status >= 500:
        return True
    raise _push.PushRefused(f"Storage refused State Pack upload ({status})")


def upload(pack_id: str, raw: bytes, blobs: dict[str, Path]) -> str:
    """Open a session, stage missing files and recover the verified revision."""
    login = _push.load_login()
    base = f"/refinement/eval-artifacts/state-packs/{pack_id}/uploads"
    request_id = str(uuid4())
    query = f"?request_id={request_id}"
    body = json.dumps({"request_id": request_id}).encode()
    with _push.client() as client:

        def post(path: str, content: bytes) -> dict:
            """Send an authenticated control request."""
            return _post(client, login, path, content)

        opened = post(base + query, raw)
        if "receipt" in opened:
            return receipt_revision(opened["receipt"], pack_id)
        uid = opened.get("upload_id")
        try:
            if not isinstance(uid, str) or str(UUID(uid)) != uid:
                raise ValueError
        except ValueError:
            raise _push.PushRefused("invalid State Pack upload ID") from None
        session = f"{base}/{uid}"
        attempts: dict[str, int] = {}

        def stage(digest: str, size: int) -> None:
            """Refresh expired targets within the per-file retry allowance."""
            target_body = json.dumps({"sha256": digest}).encode()
            while attempts.get(digest, 0) < _push._UPLOAD_ATTEMPTS:
                attempts[digest] = attempts.get(digest, 0) + 1
                target = post(session + "/target" + query, target_body)
                if _put(target, uid, digest, size, blobs[digest]):
                    return
            raise _push.PushRefused("State Pack upload kept failing")

        recover_revision: str | None = None
        try:
            revision = opened.get("revision")
            if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
                raise _push.PushRefused("invalid State Pack upload revision")
            needed = _needed(opened.get("needed"), blobs)
            while True:
                for digest, size in needed.items():
                    stage(digest, size)
                try:
                    receipt = post(session + "/finalize", body)
                except _Incomplete as exc:
                    needed = _needed(exc.needed, blobs)
                    if not needed:
                        raise _push.PushRefused("missing State Pack digests") from None
                except _push.PushRefused:
                    # Cancel returns the saved receipt if finalize already committed.
                    recover_revision = revision
                    raise
                else:
                    return receipt_revision(receipt, pack_id, revision)
        except BaseException:
            with suppress(_push.PushRefused):
                result = post(session + "/cancel", body)
                if recover_revision is not None and "cancelled" not in result:
                    return receipt_revision(result, pack_id, recover_revision)
            raise
