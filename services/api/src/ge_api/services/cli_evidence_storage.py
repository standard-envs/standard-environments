"""Storage identity for retained CLI originals; sandbox access is separate."""

from pathlib import Path

from ge_api.settings import ApiSettings
from ge_core.adapters.factory import build_object_storage
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import Settings, StorageBackend
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.storage import ObjectStorage


def private_storage_scope(public: ObjectStorage, private: ObjectStorage | None) -> str:
    """Bind the retained-original store identity without requiring new storage."""
    storage = public if private is None else private
    if isinstance(storage, LocalFileStorage):
        namespace = "local:" + str(storage._root.resolve())
    elif isinstance(storage, GcsStorage):
        namespace = "gcs:" + storage._bucket.name
    else:
        raise ValueError("unsupported retained evidence storage backend")
    return digest_bytes(namespace.encode())


def build_private_evidence_storage(
    settings: Settings, api_settings: ApiSettings, public: ObjectStorage
) -> ObjectStorage:
    configured = api_settings.protected_evidence_storage
    if configured is None:
        return public
    if configured.backend is StorageBackend.LOCAL:
        if configured.root is None:
            raise ValueError(
                "retained evidence local storage requires an explicit root"
            )
        root = Path(configured.root)
        if root.is_symlink():
            raise ValueError("retained evidence local storage must not be a symlink")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    storage = build_object_storage(settings.model_copy(update={"storage": configured}))
    private_storage_scope(public, storage)
    return storage
