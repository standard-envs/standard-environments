import io
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.adapters.s3_storage import S3Storage, copy_bundle, key_for
from ge_core.layer_manifest import digest_bytes


class S3:
    def __init__(self):
        self.objects = {}

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def put_object(self, *, Bucket, Key, Body, **kwargs):
        if kwargs.get("IfNoneMatch") == "*" and Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body if isinstance(Body, bytes) else Body.read()
        return {}

    def get_object(self, *, Bucket, Key, **kwargs):
        return {"Body": io.BytesIO(self.objects[Key])}

    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self.objects[key])

    def delete_object(self, *, Bucket, Key):
        self.objects.pop(Key, None)
        return {}


async def test_roundtrip_and_dependency_copy_preserve_digest(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "empty").mkdir()
    (source / "run.sh").write_text("echo true\n")
    (source / "run.sh").chmod(0o755)
    local = LocalFileStorage(tmp_path / "local")
    receipt = await local.put_dir_layered(source)
    target = S3Storage("bucket", client=S3())
    await copy_bundle(local, target, receipt.digest)
    output = tmp_path / "output"
    await target.materialise_dir(receipt.digest, output)
    assert LocalFileStorage.archive_dir(source) == LocalFileStorage.archive_dir(output)
    assert (output / "run.sh").stat().st_mode & 0o111
    assert (output / "empty").is_dir()


async def test_corrupt_existing_object_is_not_acknowledged():
    client = S3()
    body = b"original"
    client.objects[key_for(digest_bytes(body))] = b"corrupted"
    storage = S3Storage("bucket", client=client)
    with pytest.raises(ValueError, match="content address"):
        await storage.put_bytes(body)


@pytest.mark.parametrize(
    "digest", ["sha256:" + "z" * 64, "sha256:../x", "md5:" + "a" * 64]
)
def test_key_rejects_invalid_addresses(digest):
    with pytest.raises(ValueError):
        key_for(digest)


async def test_stat_and_delete_roundtrip():
    client = S3()
    storage = S3Storage("bucket", client=client)
    stored = await storage.put_bytes(b"459 s3 delete-by-digest payload")

    assert await storage.stat(stored.digest) == stored.size_bytes
    assert await storage.delete(stored.digest) is True

    assert not await storage.exists(stored.digest)
    with pytest.raises(FileNotFoundError):
        await storage.stat(stored.digest)
    assert await storage.delete(stored.digest) is False


async def test_digest_validation_precedes_file_upload(tmp_path):
    source = tmp_path / "file"
    source.write_bytes(b"bad")
    client = S3()
    with pytest.raises(ValueError, match="source digest"):
        await S3Storage("bucket", client=client).put_file(
            source, expected_digest=digest_bytes(b"good")
        )
    assert client.objects == {}


async def test_multipart_verifies_whole_content_before_conditional_publication(
    tmp_path, monkeypatch
):
    import ge_core.adapters.s3_storage as module

    monkeypatch.setattr(module, "MULTIPART_BYTES", 8)
    data = b"verified content" * 4
    digest = digest_bytes(data)
    source = tmp_path / "large"
    source.write_bytes(data)

    class Multipart(S3):
        def __init__(self):
            super().__init__()
            self.parts = []
            self.aborted = False
            self.completed = False

        def create_multipart_upload(self, **kwargs):
            return {"UploadId": "upload"}

        def upload_part(self, **kwargs):
            self.parts.append(kwargs["Body"])
            return {"ETag": str(kwargs["PartNumber"])}

        def complete_multipart_upload(self, **kwargs):
            assert kwargs["IfNoneMatch"] == "*"
            assert b"".join(self.parts) == data
            self.completed = True

        def abort_multipart_upload(self, **kwargs):
            self.aborted = True

    client = Multipart()
    stored = await S3Storage("bucket", client=client).put_file(
        source, expected_digest=digest
    )
    assert stored.digest == digest and stored.size_bytes == len(data)
    assert client.completed and not client.aborted

    class Interrupted(Multipart):
        def upload_part(self, **kwargs):
            raise TimeoutError("transport interrupted")

    client = Interrupted()
    with pytest.raises(TimeoutError):
        await S3Storage("bucket", client=client).put_file(
            source, expected_digest=digest
        )
    assert client.aborted and not client.completed


class ConflictingS3(S3):
    """S3 answers overlapping IfNoneMatch writes with 409 ConditionalRequestConflict."""

    def __init__(self, conflicts):
        super().__init__()
        self.conflicts = conflicts
        self.attempts = 0

    def put_object(self, *, Bucket, Key, Body, **kwargs):
        self.attempts += 1
        if self.conflicts:
            self.conflicts -= 1
            raise ClientError(
                {"Error": {"Code": "ConditionalRequestConflict"}}, "PutObject"
            )
        return super().put_object(Bucket=Bucket, Key=Key, Body=Body, **kwargs)


async def test_put_bytes_retries_a_conditional_request_conflict():
    """Codex PR 248: parallel jobs publishing one blob raced to a 409 that
    surfaced as a launch failure; S3NamedObjectStore.create already retries it."""
    client = ConflictingS3(conflicts=1)
    body = b"shared blob"
    stored = await S3Storage("bucket", client=client).put_bytes(body)
    assert stored.digest == digest_bytes(body)
    assert client.objects[key_for(stored.digest)] == body
    assert client.attempts == 2


async def test_put_file_conflict_then_loss_verifies_the_winner(tmp_path):
    client = ConflictingS3(conflicts=1)
    body = b"shared file"
    source = tmp_path / "blob"
    source.write_bytes(body)
    digest = digest_bytes(body)
    client.objects[key_for(digest)] = body
    stored = await S3Storage("bucket", client=client).put_file(
        source, expected_digest=digest
    )
    assert stored.size_bytes == len(body)
    assert client.attempts == 2


async def test_a_selective_materialisation_fetches_only_what_it_selects(tmp_path):
    """Pre-push review (445): `S3Storage.materialise_dir(select=...)` shipped with no
    behaviour verified; the AWS lane's slice reads and ingest extraction use it."""
    source = tmp_path / "source"
    (source / "keep").mkdir(parents=True)
    (source / "keep" / "result.json").write_text("{}")
    (source / "skip").mkdir()
    big = b"x" * 4096
    (source / "skip" / "apex_final.tar.gz").write_bytes(big)
    local = LocalFileStorage(tmp_path / "local")
    receipt = await local.put_dir_layered(source)

    class RecordingS3(S3):
        def __init__(self):
            super().__init__()
            self.fetched: list[str] = []

        def get_object(self, *, Bucket, Key, **kwargs):
            self.fetched.append(Key)
            return super().get_object(Bucket=Bucket, Key=Key, **kwargs)

        def download_file(self, bucket, key, path):
            self.fetched.append(key)
            super().download_file(bucket, key, path)

    client = RecordingS3()
    target = S3Storage("bucket", client=client)
    await copy_bundle(local, target, receipt.digest)
    big_key = next(key for key, body in client.objects.items() if body == big)
    client.fetched.clear()

    output = tmp_path / "output"
    await target.materialise_dir(
        receipt.digest, output, select=lambda entry: not entry.path.startswith("skip/")
    )

    assert (output / "keep" / "result.json").read_text() == "{}"
    assert not (output / "skip" / "apex_final.tar.gz").exists()
    assert big_key not in client.fetched
