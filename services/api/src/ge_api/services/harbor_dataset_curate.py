"""Writer half of the V1 canonical dataset envelope.

M1 reads a canonical envelope and M2/M3 publish it; until now the only thing
that *wrote* one lived in `services/api/tests/harbor_dataset_test_support.py`,
where no production caller could reach it. The curator needs exactly these
three primitives -- content-addressed object writes, the canonical manifest
serialisation, and the digest spelling both share -- so they move here rather
than being reimplemented alongside.

The byte-for-byte contract is load-bearing: every M1/M2/M3 fixture digest is a
pinned receipt from a real acceptance run, so the two-level object fanout, the
RFC 8785 canonicalisation, and the single trailing LF are all part of the
format rather than incidental formatting.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import rfc8785

from ge_core.layer_manifest import digest_bytes

__all__ = ["MANIFEST_NAME", "digest_bytes", "write_manifest", "write_object"]

MANIFEST_NAME = "harbor-dataset-manifest.v1.json"


def write_object(root: Path, data: bytes) -> str:
    """Store `data` in the envelope's CAS and return its digest.

    The two-level `aa/bb/<hex>` fanout under `objects/sha256` is the layout
    `LocalManifestReader` resolves against, so it is a format constant and not
    a directory-sharding preference.
    """
    digest = digest_bytes(data)
    hexdigest = digest.removeprefix("sha256:")
    target = root / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return digest


def write_manifest(root: Path, document: dict[str, Any]) -> str:
    """Serialise `document` canonically to the envelope root and digest it.

    RFC 8785 plus exactly one trailing newline: the manifest digest a
    publication pins is taken over these bytes, so a formatter that reflows
    the JSON or drops the LF changes every downstream receipt.
    """
    raw = rfc8785.dumps(document) + b"\n"
    (root / MANIFEST_NAME).write_bytes(raw)
    return digest_bytes(raw)
