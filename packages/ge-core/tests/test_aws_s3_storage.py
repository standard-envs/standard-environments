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
