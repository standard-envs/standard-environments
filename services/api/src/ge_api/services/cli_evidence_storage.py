"""Separate operator-owned storage for protected CLI evidence originals."""

import os
import stat
from pathlib import Path

from ge_api.settings import ApiSettings
from ge_core.adapters.factory import build_object_storage
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import Settings, StorageBackend
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.storage import ObjectStorage


def private_storage_scope(public: ObjectStorage, private: ObjectStorage | None) -> str:
    """Bind native store identity, refusing aliases and public-CAS fallbacks."""
    if private is None or private is public:
        raise ValueError("protected evidence requires separate private storage")
    if isinstance(private, LocalFileStorage):
        private_root = private._root.resolve()
        if isinstance(public, LocalFileStorage):
            public_root = public._root.resolve()
            if private_root.is_relative_to(public_root) or public_root.is_relative_to(
                private_root
            ):
                raise ValueError("protected storage roots must not overlap")
        elif not isinstance(public, GcsStorage):
            raise ValueError("unsupported public storage isolation boundary")
        info = private_root.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("protected local storage must be owner-only")
        namespace = "local:" + str(private_root)
    elif isinstance(private, GcsStorage):
        if isinstance(public, GcsStorage):
            if private._bucket.name == public._bucket.name:
                raise ValueError("protected storage buckets must differ")
        elif not isinstance(public, LocalFileStorage):
            raise ValueError("unsupported public storage isolation boundary")
        namespace = "gcs:" + private._bucket.name
    else:
        raise ValueError("unsupported private storage isolation boundary")
    # Provenance binds the namespace without exposing a host-local path.
    return digest_bytes(namespace.encode())


def build_private_evidence_storage(
    settings: Settings, api_settings: ApiSettings, public: ObjectStorage
) -> ObjectStorage:
    configured = api_settings.protected_evidence_storage
    if configured is None:
        raise ValueError("protected evidence storage must be explicitly configured")
    if configured.backend is StorageBackend.LOCAL:
        if configured.root is None:
            raise ValueError("protected local storage requires an explicit root")
        root = Path(configured.root)
        if root.is_symlink():
            raise ValueError("protected local storage must not be a symlink")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private = build_object_storage(settings.model_copy(update={"storage": configured}))
    private_storage_scope(public, private)
    return private
