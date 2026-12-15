"""Unit tests for the GCP Batch canary identity probe harness."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Callable
from typing import Any
from uuid import UUID

import pytest
from google.api_core.exceptions import (
    Forbidden,
    NotFound,
    PermissionDenied,
    ServiceUnavailable,
)

from ge_core.gcp_batch.identity_probe import (
    ProbeClients,
    ProbeConfig,
    is_forbidden_error,
    main,
    run_probe,
    secret_version_name,
)
from ge_core.gcp_batch.manifest import BatchPhase, done_object, manifest_object
from ge_core.gcp_batch.objects import NamedObjectMissing
from ge_core.ports.storage import StoredObject

JOB_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_JOB_ID = UUID("22222222-2222-4222-8222-222222222222")
CAS_PAYLOAD = b'{"bundle":"synthetic-cas"}'
CAS_DIGEST = f"sha256:{hashlib.sha256(CAS_PAYLOAD).hexdigest()}"
OWN_SECRET_VALUE = "super-secret-own-token-never-print"
OTHER_SECRET_VALUE = "super-secret-sibling-token-never-print"


class PolicyNamedStore:
    """In-memory NamedObjectStore enforcing explicit per-prefix exceptions."""

    def __init__(
        self,
        initial: dict[str, bytes] | None = None,
        *,
        on_read: Callable[[str], BaseException | None] | None = None,
        on_write: Callable[[str], BaseException | None] | None = None,
        on_list: Callable[[str], BaseException | None] | None = None,
    ) -> None:
        """Initialise stored objects and optional fault hooks."""
        self.objects: dict[str, bytes] = dict(initial or {})
        self.list_prefixes: list[str] = []
        self._on_read = on_read
        self._on_write = on_write
        self._on_list = on_list

    async def read(self, name: str) -> bytes:
        """Return bytes for *name* or raise the configured policy error."""
        if self._on_read is not None and (err := self._on_read(name)) is not None:
            raise err
        if name not in self.objects:
            raise NamedObjectMissing(name)
        return self.objects[name]

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        """Return up to *max_bytes* of *name*."""
        return (await self.read(name))[:max_bytes]

    async def write(self, name: str, data: bytes) -> None:
        """Store *data* at *name* unless refused by the write hook."""
        if self._on_write is not None and (err := self._on_write(name)) is not None:
            raise err
        self.objects[name] = data

    async def exists(self, name: str) -> bool:
        """Return whether *name* exists in memory."""
        return name in self.objects

    async def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> AsyncIterator[str]:
        """Yield sorted names under *prefix* after checking the list hook."""
        self.list_prefixes.append(prefix)
        if self._on_list is not None and (err := self._on_list(prefix)) is not None:
            raise err
        matches = sorted(
            key for key in self.objects if key.startswith(prefix) and key > after
        )
        if limit is not None:
            matches = matches[:limit]
        for key in matches:
            yield key

    async def delete_prefix(self, prefix: str) -> int:
        """Delete objects under *prefix* and return the count."""
        keys = [key for key in self.objects if key.startswith(prefix)]
        for key in keys:
            del self.objects[key]
        return len(keys)


class PolicyCasStorage:
    """In-memory CAS stub implementing get_prefix and put_bytes."""

    def __init__(
        self,
        initial: dict[str, bytes] | None = None,
        *,
        on_read: Callable[[str], BaseException | None] | None = None,
        write_error: BaseException | None = None,
    ) -> None:
        """Initialise digest map and optional read/write fault hooks."""
        self.blobs: dict[str, bytes] = dict(initial or {})
        self._on_read = on_read
        self._write_error = write_error

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Return up to *max_bytes* for *digest* or raise the configured error."""
        if self._on_read is not None and (err := self._on_read(digest)) is not None:
            raise err
        if digest not in self.blobs:
            raise FileNotFoundError(digest)
        return self.blobs[digest][:max_bytes]

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        """Store *data* by sha256 digest unless a write error is configured."""
        if self._write_error is not None:
            raise self._write_error
        digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
        self.blobs[digest] = data
        return StoredObject(
            digest=digest, size_bytes=len(data), content_type=content_type
        )


def _canary_clients() -> tuple[
    PolicyNamedStore, PolicyCasStorage, PolicyNamedStore, ProbeClients
]:
    """Build mocked clients matching an isolated ADR-0036 canary identity."""
    own_prefix = f"jobs/{JOB_ID}/"

    def deny_outside_own(path: str) -> BaseException | None:
        """Forbid any Batch bucket access outside the canary job prefix."""
        if not path.startswith(own_prefix):
            return Forbidden(f"403 denied on {path}")
        return None

    def deny_cas_outside_sha256(path: str) -> BaseException | None:
        """Forbid CAS writes outside sha256/."""
        if not path.startswith("sha256/"):
            return Forbidden(f"403 denied on CAS {path}")
        return None

    batch_store = PolicyNamedStore(
        initial={manifest_object(JOB_ID, BatchPhase.AGENT): b'{"schema_version":1}'},
        on_read=deny_outside_own,
        on_write=deny_outside_own,
        on_list=deny_outside_own,
    )
    cas_storage = PolicyCasStorage(initial={CAS_DIGEST: CAS_PAYLOAD})
    cas_named_store = PolicyNamedStore(on_write=deny_cas_outside_sha256)

    def read_secret(version: str) -> str:
        """Allow the canary secret and deny sibling secrets with PermissionDenied."""
        if f"ge-job-{JOB_ID}" in version:
            return OWN_SECRET_VALUE
        raise PermissionDenied(f"denied secret {version}")

    clients = ProbeClients(
        batch_store=batch_store,
        cas_storage=cas_storage,
        cas_named_store=cas_named_store,
        read_secret=read_secret,
    )
    return batch_store, cas_storage, cas_named_store, clients


def _full_config(**overrides: Any) -> ProbeConfig:
    """Create a ProbeConfig enabling every allow and deny check."""
    values: dict[str, Any] = {
        "project": "test-project",
        "bucket": "test-batch-bucket",
        "job_id": JOB_ID,
        "other_job_id": OTHER_JOB_ID,
        "phase": BatchPhase.AGENT,
        "own_secret": f"ge-job-{JOB_ID}",
        "other_secret": f"ge-job-{OTHER_JOB_ID}",
        "cas_bucket": "test-cas-bucket",
        "cas_read_digest": CAS_DIGEST,
        "cas_write_probe": True,
    }
    values.update(overrides)
    return ProbeConfig(**values)


async def test_probe_passes_when_allow_succeeds_and_deny_returns_403() -> None:
    """Every allow and deny check passes under isolated canary permissions."""
    batch_store, cas_storage, _, clients = _canary_clients()
    report = await run_probe(_full_config(), clients)

    assert report.passed is True
    by_name = {check.name: check for check in report.checks}
    assert set(by_name) == {
        "own_manifest_read",
        "own_live_relay_resume",
        "own_done_create_overwrite",
        "own_secret_read",
        "cas_read",
        "cas_sha256_create",
        "deny_sibling_write",
        "deny_sibling_read",
        "deny_sibling_list",
        "deny_cas_outside_sha256_write",
        "deny_sibling_secret_read",
    }
    assert all(check.passed for check in report.checks)
    assert any(
        prefix.startswith(f"jobs/{JOB_ID}/agent/live/probe-trial-")
        and prefix.endswith("/batches/")
        for prefix in batch_store.list_prefixes
    )
    assert f"jobs/{OTHER_JOB_ID}/" in batch_store.list_prefixes
    done_path = done_object(JOB_ID, BatchPhase.AGENT)
    assert done_path not in batch_store.objects
    done_target = by_name["own_done_create_overwrite"].target
    assert done_target.startswith(f"{done_path}.sta-325-")
    assert done_target.endswith(".json")
    assert json.loads(batch_store.objects[done_target]) == {
        "probe": "sta-325",
        "step": "overwrite",
    }
    assert len(cas_storage.blobs) == 2
    assert OWN_SECRET_VALUE not in report.format_json()
    assert OWN_SECRET_VALUE not in report.format_plain()


async def test_optional_checks_are_omitted_when_flags_unset() -> None:
    """Only core Batch allow and sibling deny checks run without optional flags."""
    _, _, _, clients = _canary_clients()
    config = ProbeConfig(
        project="test-project",
        bucket="test-batch-bucket",
        job_id=JOB_ID,
        other_job_id=OTHER_JOB_ID,
    )
    report = await run_probe(config, clients)

    assert report.passed is True
    assert [check.name for check in report.checks] == [
        "own_manifest_read",
        "own_live_relay_resume",
        "own_done_create_overwrite",
        "deny_sibling_write",
        "deny_sibling_read",
        "deny_sibling_list",
    ]


async def test_seed_manifest_creates_and_reads_own_manifest() -> None:
    """Enabling seed_manifest writes a synthetic manifest when absent."""
    batch_store, _, _, clients = _canary_clients()
    batch_store.objects.clear()
    report = await run_probe(_full_config(seed_manifest=True), clients)

    assert report.passed is True
    assert manifest_object(JOB_ID, BatchPhase.AGENT) in batch_store.objects


async def test_seed_manifest_refuses_to_overwrite_existing_manifest() -> None:
    """Enabling seed_manifest fails rather than clobbering an existing manifest."""
    batch_store, _, _, clients = _canary_clients()
    original = batch_store.objects[manifest_object(JOB_ID, BatchPhase.AGENT)]
    report = await run_probe(_full_config(seed_manifest=True), clients)
    by_name = {check.name: check for check in report.checks}

    assert report.passed is False
    assert by_name["own_manifest_read"].passed is False
    assert "refusing to overwrite" in by_name["own_manifest_read"].detail
    assert batch_store.objects[manifest_object(JOB_ID, BatchPhase.AGENT)] == original


async def test_live_relay_uses_fresh_trial_namespace_per_run() -> None:
    """Each run writes under a fresh nonce trial so existing trials stay untouched."""
    batch_store, _, _, clients = _canary_clients()
    existing_prefix = f"jobs/{JOB_ID}/agent/live/probe-trial/batches/"
    batch1 = f"{existing_prefix}00000001.jsonl"
    batch2 = f"{existing_prefix}00000002.jsonl"
    sentinel1 = b'{"existing":true,"seq":1}\n'
    sentinel2 = b'{"existing":true,"seq":2}\n'
    batch_store.objects[batch1] = sentinel1
    batch_store.objects[batch2] = sentinel2

    first = await run_probe(_full_config(), clients)
    second = await run_probe(_full_config(), clients)
    first_check = {c.name: c for c in first.checks}["own_live_relay_resume"]
    second_check = {c.name: c for c in second.checks}["own_live_relay_resume"]

    assert first.passed is True
    assert second.passed is True
    assert first_check.target != existing_prefix
    assert second_check.target != existing_prefix
    assert first_check.target != second_check.target
    assert [k for k in batch_store.objects if k.startswith(existing_prefix)] == [
        batch1,
        batch2,
    ]
    assert batch_store.objects[batch1] == sentinel1
    assert batch_store.objects[batch2] == sentinel2


async def test_live_relay_refuses_to_overwrite_existing_batch() -> None:
    """Live relay check fails rather than overwriting an existing batch object."""

    class AlwaysExistingBatchStore(PolicyNamedStore):
        """Store reporting every live batch object as already present."""

        async def exists(self, name: str) -> bool:
            """Report live batch objects as existing to test overwrite refusal."""
            if "/batches/" in name:
                return True
            return await super().exists(name)

    own_prefix = f"jobs/{JOB_ID}/"
    written_batches: list[str] = []

    def track_write(path: str) -> BaseException | None:
        """Forbid outside own prefix and record any attempted batch writes."""
        if not path.startswith(own_prefix):
            return Forbidden(f"403 denied on {path}")
        if "/batches/" in path:
            written_batches.append(path)
        return None

    batch_store = AlwaysExistingBatchStore(
        initial={manifest_object(JOB_ID, BatchPhase.AGENT): b'{"schema_version":1}'},
        on_read=lambda p: None if p.startswith(own_prefix) else Forbidden("denied"),
        on_write=track_write,
        on_list=lambda p: None if p.startswith(own_prefix) else Forbidden("denied"),
    )
    report = await run_probe(
        ProbeConfig(
            project="test-project",
            bucket="test-batch-bucket",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
        ),
        ProbeClients(batch_store=batch_store),
    )
    by_name = {check.name: check for check in report.checks}

    assert report.passed is False
    assert by_name["own_live_relay_resume"].passed is False
    assert "refusing to overwrite" in by_name["own_live_relay_resume"].detail
    assert written_batches == []


@pytest.mark.parametrize(
    "existing_done",
    [b'{"status":"succeeded"}', b"not-json"],
)
async def test_done_check_preserves_existing_done_and_passes(
    existing_done: bytes,
) -> None:
    """Existing done.json stays intact while the probe overwrites a disposable key."""
    batch_store, _, _, clients = _canary_clients()
    done_path = done_object(JOB_ID, BatchPhase.AGENT)
    batch_store.objects[done_path] = existing_done

    report = await run_probe(_full_config(), clients)
    by_name = {check.name: check for check in report.checks}

    assert report.passed is True
    assert by_name["own_done_create_overwrite"].passed is True
    done_target = by_name["own_done_create_overwrite"].target
    assert done_target.startswith(f"{done_path}.sta-325-")
    assert done_target != done_path
    assert batch_store.objects[done_path] == existing_done
    assert json.loads(batch_store.objects[done_target]) == {
        "probe": "sta-325",
        "step": "overwrite",
    }


async def test_done_check_refuses_to_overwrite_existing_probe_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An existing object at the disposable done-probe key is never overwritten."""
    batch_store, _, _, clients = _canary_clients()
    fixed = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    done_path = done_object(JOB_ID, BatchPhase.AGENT)
    target = f"{done_path}.sta-325-{fixed.hex[:12]}.json"
    batch_store.objects[target] = b'{"existing":true}'
    monkeypatch.setattr("ge_core.gcp_batch.identity_probe.uuid4", lambda: fixed)

    report = await run_probe(_full_config(), clients)
    by_name = {check.name: check for check in report.checks}

    assert report.passed is False
    assert by_name["own_done_create_overwrite"].passed is False
    assert "refusing to overwrite" in by_name["own_done_create_overwrite"].detail
    assert batch_store.objects[target] == b'{"existing":true}'


async def test_deny_write_failure_attempts_cleanup_and_reports_outcome() -> None:
    """Unexpectedly allowed deny writes clean up stray objects and report status."""

    class NoDeleteNamedStore(PolicyNamedStore):
        """Permissive write store whose delete_prefix raises Forbidden."""

        async def delete_prefix(self, prefix: str) -> int:
            """Simulate a CAS SA without delete permission during cleanup."""
            raise Forbidden(f"cannot delete {prefix}")

    batch_store = PolicyNamedStore(
        initial={manifest_object(JOB_ID, BatchPhase.AGENT): b'{"schema_version":1}'}
    )
    cas_named = NoDeleteNamedStore()
    clients = ProbeClients(batch_store=batch_store, cas_named_store=cas_named)
    report = await run_probe(
        ProbeConfig(
            project="test-project",
            bucket="test-batch-bucket",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
            cas_bucket="test-cas-bucket",
        ),
        clients,
    )
    by_name = {check.name: check for check in report.checks}

    assert report.passed is False
    assert by_name["deny_sibling_write"].passed is False
    assert "cleanup removed 1 object(s)" in by_name["deny_sibling_write"].detail
    assert not any(
        key.startswith(f"jobs/{OTHER_JOB_ID}/") for key in batch_store.objects
    )
    assert by_name["deny_cas_outside_sha256_write"].passed is False
    assert (
        "cleanup failed (Forbidden)" in by_name["deny_cas_outside_sha256_write"].detail
    )


@pytest.mark.parametrize(
    ("failure_case", "failed_check"),
    [
        ("manifest_forbidden", "own_manifest_read"),
        ("manifest_missing", "own_manifest_read"),
        ("live_list_forbidden", "own_live_relay_resume"),
        ("done_overwrite_forbidden", "own_done_create_overwrite"),
        ("own_secret_forbidden", "own_secret_read"),
        ("cas_read_forbidden", "cas_read"),
        ("cas_write_forbidden", "cas_sha256_create"),
    ],
)
async def test_allow_checks_fail_when_denied_or_broken(
    failure_case: str, failed_check: str
) -> None:
    """Each allow check fails independently when its operation is refused."""
    batch_store, cas_storage, cas_named, clients = _canary_clients()
    write_counts: dict[str, int] = {}

    if failure_case == "manifest_forbidden":
        orig_read = batch_store._on_read
        batch_store._on_read = lambda path: (
            Forbidden("denied")
            if path == manifest_object(JOB_ID, BatchPhase.AGENT)
            else (orig_read(path) if orig_read else None)
        )
    elif failure_case == "manifest_missing":
        batch_store.objects.clear()
    elif failure_case == "live_list_forbidden":
        batch_store._on_list = lambda _prefix: Forbidden("managed folder list denied")
    elif failure_case == "done_overwrite_forbidden":
        orig_write = batch_store._on_write

        def deny_second_done_write(path: str) -> BaseException | None:
            """Allow first create of the disposable marker and deny the overwrite."""
            if path.startswith(f"{done_object(JOB_ID, BatchPhase.AGENT)}.sta-325-"):
                write_counts[path] = write_counts.get(path, 0) + 1
                if write_counts[path] >= 2:
                    return Forbidden("delete missing on overwrite")
            return orig_write(path) if orig_write else None

        batch_store._on_write = deny_second_done_write
    elif failure_case == "own_secret_forbidden":
        clients = ProbeClients(
            batch_store=batch_store,
            cas_storage=cas_storage,
            cas_named_store=cas_named,
            read_secret=lambda _v: (_ for _ in ()).throw(PermissionDenied("denied")),
        )
    elif failure_case == "cas_read_forbidden":
        cas_storage._on_read = lambda digest: (
            Forbidden("cas read denied") if digest == CAS_DIGEST else None
        )
    elif failure_case == "cas_write_forbidden":
        cas_storage._write_error = Forbidden("cas sha256 create denied")

    report = await run_probe(_full_config(), clients)
    by_name = {check.name: check for check in report.checks}

    assert report.passed is False
    assert [name for name, check in by_name.items() if not check.passed] == [
        failed_check
    ]


@pytest.mark.parametrize(
    "error_mode", ["allowed_200", "not_found_404", "transient_503"]
)
async def test_deny_checks_fail_on_allow_or_non_403_error(error_mode: str) -> None:
    """Every deny check fails when unexpectedly allowed or returning non-403."""
    if error_mode == "allowed_200":
        sibling_manifest = manifest_object(OTHER_JOB_ID, BatchPhase.AGENT)
        batch_store = PolicyNamedStore(
            initial={
                manifest_object(JOB_ID, BatchPhase.AGENT): b'{"schema_version":1}',
                sibling_manifest: b'{"sibling":true}',
            }
        )
        cas_named = PolicyNamedStore()
        read_secret = lambda version: (  # noqa: E731
            OWN_SECRET_VALUE if f"ge-job-{JOB_ID}" in version else OTHER_SECRET_VALUE
        )
    else:
        exc: BaseException = (
            NotFound("404 object absent")
            if error_mode == "not_found_404"
            else ServiceUnavailable("503 backend down")
        )
        own_prefix = f"jobs/{JOB_ID}/"
        batch_store = PolicyNamedStore(
            initial={
                manifest_object(JOB_ID, BatchPhase.AGENT): b'{"schema_version":1}'
            },
            on_read=lambda p: None if p.startswith(own_prefix) else exc,
            on_write=lambda p: None if p.startswith(own_prefix) else exc,
            on_list=lambda p: None if p.startswith(own_prefix) else exc,
        )
        cas_named = PolicyNamedStore(on_write=lambda _p: exc)

        def read_secret(version: str) -> str:
            """Return own secret and raise non-403 on sibling secret."""
            if f"ge-job-{JOB_ID}" in version:
                return OWN_SECRET_VALUE
            raise exc

    cas_storage = PolicyCasStorage(initial={CAS_DIGEST: CAS_PAYLOAD})
    clients = ProbeClients(
        batch_store=batch_store,
        cas_storage=cas_storage,
        cas_named_store=cas_named,
        read_secret=read_secret,
    )

    report = await run_probe(_full_config(), clients)
    by_name = {check.name: check for check in report.checks}

    assert report.passed is False
    for deny_name in (
        "deny_sibling_write",
        "deny_sibling_read",
        "deny_sibling_list",
        "deny_cas_outside_sha256_write",
        "deny_sibling_secret_read",
    ):
        assert by_name[deny_name].passed is False, (
            f"{deny_name} should fail on {error_mode}"
        )

    assert OTHER_SECRET_VALUE not in report.format_json()
    assert OTHER_SECRET_VALUE not in report.format_plain()


async def test_live_relay_check_fails_when_listing_returns_empty() -> None:
    """Silent empty listing fails own_live_relay_resume instead of passing."""

    class EmptyListNamedStore(PolicyNamedStore):
        """Store that writes normally but yields no names on own prefix."""

        async def names(
            self, prefix: str, *, after: str = "", limit: int | None = None
        ) -> AsyncIterator[str]:
            """Yield nothing for own prefix and raise 403 for sibling prefix."""
            if not prefix.startswith(f"jobs/{JOB_ID}/"):
                raise Forbidden("sibling denied")
            if False:
                yield ""

    own_prefix = f"jobs/{JOB_ID}/"
    batch_store = EmptyListNamedStore(
        initial={manifest_object(JOB_ID, BatchPhase.AGENT): b'{"schema_version":1}'},
        on_read=lambda p: None if p.startswith(own_prefix) else Forbidden("denied"),
        on_write=lambda p: None if p.startswith(own_prefix) else Forbidden("denied"),
    )
    clients = ProbeClients(batch_store=batch_store)
    report = await run_probe(
        ProbeConfig(
            project="test-project",
            bucket="test-batch-bucket",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
        ),
        clients,
    )

    by_name = {check.name: check for check in report.checks}
    assert report.passed is False
    assert by_name["own_live_relay_resume"].passed is False


def test_secret_version_name_and_forbidden_helpers() -> None:
    """Secret version normalization and 403 error classification match GCP shapes."""
    assert (
        secret_version_name("proj-1", "ge-job-abc")
        == "projects/proj-1/secrets/ge-job-abc/versions/latest"
    )
    assert (
        secret_version_name("proj-1", "projects/proj-1/secrets/ge-job-abc")
        == "projects/proj-1/secrets/ge-job-abc/versions/latest"
    )
    assert (
        secret_version_name("proj-1", "projects/proj-1/secrets/ge-job-abc/versions/3")
        == "projects/proj-1/secrets/ge-job-abc/versions/3"
    )
    with pytest.raises(ValueError, match="does not match"):
        secret_version_name("proj-1", "projects/p2/secrets/ge-job-abc")
    assert is_forbidden_error(Forbidden("403")) is True
    assert is_forbidden_error(PermissionDenied("403")) is True
    assert is_forbidden_error(NotFound("404")) is False
    assert is_forbidden_error(NamedObjectMissing("missing")) is False


def test_config_validation_rejects_invalid_combinations() -> None:
    """Identical job IDs, cross-project secrets, or bad options raise ValueError."""
    with pytest.raises(ValueError, match="other_job_id"):
        ProbeConfig(project="p", bucket="b", job_id=JOB_ID, other_job_id=JOB_ID)
    with pytest.raises(ValueError, match="cas_bucket"):
        ProbeConfig(
            project="p",
            bucket="b",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
            cas_write_probe=True,
        )
    with pytest.raises(ValueError, match="other_secret"):
        ProbeConfig(
            project="p",
            bucket="b",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
            own_secret=f"ge-job-{JOB_ID}",
            other_secret=f"projects/p/secrets/ge-job-{JOB_ID}/versions/latest",
        )
    with pytest.raises(ValueError, match="does not match"):
        ProbeConfig(
            project="p",
            bucket="b",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
            other_secret=f"projects/other-proj/secrets/ge-job-{OTHER_JOB_ID}",
        )
    with pytest.raises(ValueError, match="trial_name"):
        ProbeConfig(
            project="p",
            bucket="b",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
            trial_name="../escape",
        )
    with pytest.raises(ValueError, match="cas_bucket"):
        ProbeConfig(
            project="p",
            bucket="b",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
            cas_bucket="   ",
        )
    with pytest.raises(ValueError, match="cas_bucket"):
        ProbeConfig(
            project="p",
            bucket="b",
            job_id=JOB_ID,
            other_job_id=OTHER_JOB_ID,
            cas_bucket=" b ",
        )
    with pytest.raises(ValueError, match="invalid secret"):
        secret_version_name("p", "projects/p/secrets/foo/extra/bar")


@pytest.mark.parametrize(
    ("config_overrides", "missing_client"),
    [
        ({"cas_bucket": "cas", "cas_read_digest": CAS_DIGEST}, "cas_storage"),
        ({"cas_bucket": "cas", "cas_write_probe": True}, "cas_storage"),
        ({"cas_bucket": "cas"}, "cas_named_store"),
    ],
)
async def test_run_probe_validates_required_clients_before_mutating(
    config_overrides: dict[str, Any], missing_client: str
) -> None:
    """Missing optional clients fail fast before any Batch bucket write occurs."""
    batch_store, cas_storage, cas_named, _ = _canary_clients()
    before_objects = dict(batch_store.objects)
    clients = ProbeClients(
        batch_store=batch_store,
        cas_storage=None if missing_client == "cas_storage" else cas_storage,
        cas_named_store=None if missing_client == "cas_named_store" else cas_named,
    )
    config = ProbeConfig(
        project="test-project",
        bucket="test-batch-bucket",
        job_id=JOB_ID,
        other_job_id=OTHER_JOB_ID,
        **config_overrides,
    )

    with pytest.raises(ValueError, match=missing_client):
        await run_probe(config, clients)
    assert batch_store.objects == before_objects


def test_cli_json_and_plain_outputs_and_exit_codes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI prints valid JSON or plain verdicts and exits 0 only on full pass."""
    _, _, _, clients = _canary_clients()
    argv = [
        "--project",
        "test-project",
        "--bucket",
        "test-batch-bucket",
        "--job-id",
        str(JOB_ID),
        "--other-job-id",
        str(OTHER_JOB_ID),
        "--own-secret",
        f"ge-job-{JOB_ID}",
        "--other-secret",
        f"ge-job-{OTHER_JOB_ID}",
        "--cas-bucket",
        "test-cas-bucket",
        "--cas-read-digest",
        CAS_DIGEST,
        "--cas-write-probe",
        "--format",
        "json",
    ]
    exit_code = main(argv, clients=clients)
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert len(payload["checks"]) == 11
    assert all(row["status"] == "PASS" for row in payload["checks"])

    permissive_clients = ProbeClients(
        batch_store=PolicyNamedStore(
            initial={manifest_object(JOB_ID, BatchPhase.AGENT): b'{"schema_version":1}'}
        )
    )
    fail_code = main(
        [
            "--project",
            "test-project",
            "--bucket",
            "test-batch-bucket",
            "--job-id",
            str(JOB_ID),
            "--other-job-id",
            str(OTHER_JOB_ID),
            "--format",
            "plain",
        ],
        clients=permissive_clients,
    )
    assert fail_code == 1
    plain_lines = capsys.readouterr().out.strip().splitlines()
    assert any(
        line.startswith("PASS [allow] own_manifest_read") for line in plain_lines
    )
    assert any(
        line.startswith("FAIL [deny] deny_sibling_write") for line in plain_lines
    )
