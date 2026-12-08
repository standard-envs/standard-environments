"""Ingest image and local evidence decisions with input-aware doubles."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_api.services import ingest
from ge_api.services.images import ImageOrigin


async def test_image_cache_resolves_reference_once_and_preserves_origin(monkeypatch):
    """Repeated references reuse one row with the requested provenance."""
    session, context_id = object(), uuid4()
    reference = "registry.example/image:tag"
    resolved = SimpleNamespace(resolution_error=None)
    row = SimpleNamespace(image_id=uuid4())

    async def resolve(value):
        """Resolve only the requested reference."""
        assert value == reference
        return resolved

    async def record(received_session, value, *, origin, build_context_component_id):
        """Record only the resolved image with the intended origin and context."""
        assert (received_session, value, origin, build_context_component_id) == (
            session,
            resolved,
            ImageOrigin.IMPORTED,
            context_id,
        )
        return row

    resolve_mock, record_mock = (
        AsyncMock(side_effect=resolve),
        AsyncMock(side_effect=record),
    )
    monkeypatch.setattr(ingest, "resolve_image", resolve_mock)
    monkeypatch.setattr(ingest, "record_image", record_mock)
    cache = ingest.ImageCache(
        session, origin=ImageOrigin.IMPORTED, build_context_component_id=context_id
    )
    assert await cache.intern(reference) is row
    assert await cache.intern(reference) is row
    assert cache.resolutions == {reference: resolved}
    resolve_mock.assert_awaited_once_with(reference)
    record_mock.assert_awaited_once_with(
        session,
        resolved,
        origin=ImageOrigin.IMPORTED,
        build_context_component_id=context_id,
    )


async def test_image_cache_disabled_empty_and_resolution_failure(monkeypatch):
    """Disabled or empty references are skipped; an unresolved one is still recorded."""
    session = object()
    resolution = SimpleNamespace(resolution_error="not found")
    row = SimpleNamespace(image_id=uuid4())

    async def resolve(reference):
        """Resolve only the unresolved image."""
        assert reference == "missing:tag"
        return resolution

    async def record(received_session, value, *, origin, build_context_component_id):
        """Keep the unresolved fact with the requested origin."""
        assert (received_session, value, origin, build_context_component_id) == (
            session,
            resolution,
            ImageOrigin.IMPORTED,
            None,
        )
        return row

    resolver, recorder = AsyncMock(side_effect=resolve), AsyncMock(side_effect=record)
    monkeypatch.setattr(ingest, "resolve_image", resolver)
    monkeypatch.setattr(ingest, "record_image", recorder)
    disabled = ingest.ImageCache(session, origin=ImageOrigin.IMPORTED, enabled=False)
    enabled = ingest.ImageCache(session, origin=ImageOrigin.IMPORTED)
    assert await disabled.intern("missing:tag") is None
    assert await enabled.intern("") is None
    resolver.assert_not_awaited()
    assert await enabled.intern("missing:tag") is row
    assert enabled.resolutions == {"missing:tag": resolution}
    recorder.assert_awaited_once_with(
        session,
        resolution,
        origin=ImageOrigin.IMPORTED,
        build_context_component_id=None,
    )


def test_declared_images_preserves_roles_and_propagates_refusal(monkeypatch):
    """Agent and verifier references keep their roles; parser errors propagate."""
    from pathlib import Path
    from unittest.mock import Mock

    import pytest

    task_dir = Path("/dataset/task")
    metadata = SimpleNamespace(docker_image="agent:1", verifier_docker_image="verify:2")
    parser = Mock(return_value=metadata)
    monkeypatch.setattr(ingest, "parse_bundle", parser)
    assert ingest._declared_images(task_dir) == [
        ("agent:1", "agent"),
        ("verify:2", "verifier"),
    ]
    parser.assert_called_once_with(task_dir)
    metadata.docker_image = None
    assert ingest._declared_images(task_dir) == [("verify:2", "verifier")]
    parser.side_effect = ValueError("refused")
    with pytest.raises(ValueError, match="refused"):
        ingest._declared_images(task_dir)


def _has_filter(statement, column, operator, value):
    """Match one column comparison and its input literal in a SQL expression."""
    from sqlalchemy.sql import visitors

    return any(
        getattr(getattr(node, "left", None), "name", None) == column
        and getattr(node, "operator", None) is operator
        and getattr(getattr(node, "right", None), "value", None) == value
        for node in visitors.iterate(statement)
    )


class _Factory:
    """Expose mapped columns for selects and lightweight values for inserts."""

    def __init__(self, model, build):
        """Keep the real table and the replacement value builder."""
        from unittest.mock import Mock

        self.model = model
        self.build = Mock(side_effect=build)

    def __clause_element__(self):
        """Expose the mapped table to SQLAlchemy."""
        return self.model.__table__

    def __getattr__(self, name):
        """Expose real mapped columns while constructing filters."""
        return getattr(self.model, name)

    def __call__(self, **fields):
        """Build a lightweight value instead of a mapped database row."""
        return self.build(**fields)


async def test_link_images_preserves_roles_reuses_links_and_reports_unresolved(
    monkeypatch,
):
    """Existing links stay intact; a new unresolved verifier is linked and reported."""
    import operator
    from pathlib import Path
    from unittest.mock import Mock

    task_dir, task_id = Path("/dataset/task"), uuid4()
    agent = SimpleNamespace(image_id=uuid4(), resolved_digest="sha256:agent")
    verifier = SimpleNamespace(image_id=uuid4(), resolved_digest=None)
    declared = [("agent:1", "agent"), ("verify:2", "verifier"), ("absent:3", "agent")]
    outcome = SimpleNamespace(images=[], unresolved_images=[])

    def declarations(path):
        """Return only this task's declared roles."""
        assert path == task_dir
        return list(declared)

    parser = Mock(side_effect=declarations)
    monkeypatch.setattr(ingest, "_declared_images", parser)

    async def to_thread(function, path):
        """Invoke only the declared-image reader with this task path."""
        assert function is parser and path == task_dir
        return function(path)

    monkeypatch.setattr(ingest.asyncio, "to_thread", AsyncMock(side_effect=to_thread))

    async def intern(reference):
        """Resolve the two known references; the absent image has no row."""
        assert reference in {"agent:1", "verify:2", "absent:3"}
        return {"agent:1": agent, "verify:2": verifier, "absent:3": None}[reference]

    images = SimpleNamespace(enabled=True, intern=AsyncMock(side_effect=intern))
    link_factory = _Factory(
        ingest.TaskEnvironmentImage, lambda **fields: SimpleNamespace(**fields)
    )
    monkeypatch.setattr(ingest, "TaskEnvironmentImage", link_factory)

    async def scalar(statement):
        """Return a match only for the already-linked agent image."""
        assert _has_filter(statement, "task_id", operator.eq, task_id)
        pairs = [(agent.image_id, "agent"), (verifier.image_id, "verifier")]
        matching = [
            (image_id, role)
            for image_id, role in pairs
            if _has_filter(statement, "image_id", operator.eq, image_id)
            and _has_filter(statement, "role", operator.eq, role)
        ]
        assert len(matching) == 1
        return task_id if matching[0] == pairs[0] else None

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar), add=Mock(), flush=AsyncMock()
    )
    await ingest._link_images(session, task_id, task_dir, images, outcome)
    assert outcome.images == ["agent:1", "verify:2", "absent:3"]
    assert outcome.unresolved_images == ["verify:2"]
    assert link_factory.build.call_args.kwargs == {
        "task_id": task_id,
        "image_id": verifier.image_id,
        "role": "verifier",
    }
    session.add.assert_called_once()
    session.flush.assert_awaited_once()
    assert images.intern.await_count == 3 and session.scalar.await_count == 2


async def test_link_images_with_disabled_cache_only_reports_declarations(monkeypatch):
    """A disabled cache does not resolve or write any declared image."""
    from pathlib import Path
    from unittest.mock import Mock

    task_dir, task_id = Path("/dataset/task"), uuid4()
    outcome = SimpleNamespace(images=[], unresolved_images=[])

    def declared(path):
        """Return the one image declared by this task."""
        assert path == task_dir
        return [("agent:1", "agent")]

    async def to_thread(function, path):
        """Call the exact declared-image reader for the task."""
        assert function is declared and path == task_dir
        return function(path)

    monkeypatch.setattr(ingest, "_declared_images", declared)
    monkeypatch.setattr(ingest.asyncio, "to_thread", AsyncMock(side_effect=to_thread))
    session = SimpleNamespace(scalar=AsyncMock(), add=Mock(), flush=AsyncMock())
    images = ingest.ImageCache(session, origin=ImageOrigin.IMPORTED, enabled=False)
    intern_mock = AsyncMock()
    monkeypatch.setattr(images, "intern", intern_mock)
    await ingest._link_images(session, task_id, task_dir, images, outcome)
    assert outcome.images == ["agent:1"] and outcome.unresolved_images == []
    intern_mock.assert_not_awaited()
    session.scalar.assert_not_awaited()
    session.flush.assert_not_awaited()


async def test_upsert_part_component_reuses_digest_or_creates_catalog_entry(
    monkeypatch,
):
    """Existing components are reused; new parts get the correct qualified identity."""
    import operator
    from unittest.mock import Mock

    from human_review_session_support import REVIEWER

    part = SimpleNamespace(name="environment", digest="sha256:part", component_id=None)
    existing = SimpleNamespace(component_id=uuid4())
    selected = SimpleNamespace(value=existing)
    factory = _Factory(
        ingest.RegistryComponent,
        lambda **fields: SimpleNamespace(component_id=uuid4(), **fields),
    )
    monkeypatch.setattr(ingest, "RegistryComponent", factory)

    async def scalar(statement):
        """Look up only environment components with the requested digest."""
        assert _has_filter(
            statement, "kind", operator.eq, ingest.ComponentKind.ENVIRONMENT_IMAGE
        )
        assert _has_filter(statement, "digest", operator.eq, part.digest)
        return selected.value

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar), add=Mock(), flush=AsyncMock()
    )
    assert (
        await ingest._upsert_part_component(
            session,
            REVIEWER,
            qualified="acme/task",
            version="v1",
            part=part,
            description="details",
        )
        is existing
    )
    assert part.component_id == existing.component_id
    session.add.assert_not_called()
    selected.value = None
    created = await ingest._upsert_part_component(
        session,
        REVIEWER,
        qualified="acme/task",
        version="v1",
        part=part,
        description="details",
    )
    assert factory.build.call_args.kwargs == {
        "kind": ingest.ComponentKind.ENVIRONMENT_IMAGE,
        "org": "acme",
        "name": "task-environment",
        "version": "v1",
        "digest": "sha256:part",
        "publisher_id": REVIEWER.user_id,
        "description": "details",
    }
    assert part.component_id == created.component_id
    session.add.assert_called_once_with(created)
    session.flush.assert_awaited_once()


def test_read_json_accepts_objects_and_treats_bad_files_as_absent(
    tmp_path, monkeypatch
):
    """Missing, malformed, non-object and unreadable evidence is not a JSON object."""
    from pathlib import Path

    good, array, malformed, invalid, unreadable = (
        tmp_path / name
        for name in (
            "good.json",
            "array.json",
            "bad.json",
            "invalid.json",
            "unreadable.json",
        )
    )
    good.write_text('{"harbor":{"version":"1.2"}}', encoding="utf-8")
    array.write_text("[1, 2]", encoding="utf-8")
    malformed.write_text("{", encoding="utf-8")
    invalid.write_bytes(b"\xff")
    unreadable.write_text("{}", encoding="utf-8")
    original = Path.read_text

    def read_text(path, *args, **kwargs):
        """Raise the filesystem error only for the designated file."""
        if path == unreadable:
            raise OSError("unreadable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert ingest._read_json(good) == {"harbor": {"version": "1.2"}}
    assert ingest._read_json(array) is None
    assert ingest._read_json(malformed) is None
    assert ingest._read_json(invalid) is None
    assert ingest._read_json(unreadable) is None
    assert ingest._read_json(tmp_path / "missing.json") is None


def test_environment_uses_first_valid_trial_or_docker(monkeypatch):
    """Environment comes from the first trial only, defaulting when unusable."""
    from pathlib import Path
    from unittest.mock import Mock

    job_dir = Path("/job")
    state = SimpleNamespace(value=None)

    def read(path):
        """Return evidence only for this job's lock file."""
        assert path == job_dir / "lock.json"
        return state.value

    reader = Mock(side_effect=read)
    monkeypatch.setattr(ingest, "_read_json", reader)
    for value, expected in [
        (
            {
                "trials": [
                    {"environment": {"type": "gcp"}},
                    {"environment": {"type": "docker"}},
                ]
            },
            "gcp",
        ),
        ({"trials": []}, "docker"),
        ({"trials": [None]}, "docker"),
        ({"trials": [{"environment": {"type": 3}}]}, "docker"),
        (None, "docker"),
    ]:
        state.value = value
        assert ingest._environment_of(job_dir) == expected
    assert reader.call_count == 5


def test_harbor_version_prefers_nearest_valid_lock(monkeypatch):
    """A valid parent lock is evidence after unusable locks under the dataset."""
    import shutil
    from pathlib import Path
    from unittest.mock import Mock

    root = Path("/evidence/dataset")
    first, second, parent = (
        root / "a/lock.json",
        root / "b/lock.json",
        root.parent / "other/lock.json",
    )

    def rglob(path, pattern):
        """Yield lock paths for exactly the root or its parent."""
        assert pattern == "lock.json" and path in {root, root.parent}
        return iter([second, first] if path == root else [parent])

    def read(path):
        """Return the evidence for each lock path, not a canned global answer."""
        return {
            first: {},
            second: {"harbor": {"version": ""}},
            parent: {"harbor": {"version": "0.3.1"}},
        }[path]

    monkeypatch.setattr(Path, "rglob", rglob)
    reader = Mock(side_effect=read)
    monkeypatch.setattr(ingest, "_read_json", reader)
    which = Mock(side_effect=AssertionError("CLI should not run when evidence exists"))
    monkeypatch.setattr(shutil, "which", which)
    assert ingest.detect_harbor_version(root) == "0.3.1"
    assert [item.args[0] for item in reader.call_args_list] == [first, second, parent]
    which.assert_not_called()


def test_harbor_version_cli_fallback_handles_absence_errors_and_output(monkeypatch):
    """No lock falls back to the CLI, accepting stdout even for a nonzero exit."""
    import shutil
    import subprocess
    from pathlib import Path
    from unittest.mock import Mock

    root = Path("/evidence/dataset")
    state = SimpleNamespace(
        executable="/bin/harbor",
        result=SimpleNamespace(stdout="harbor 0.3\nextra\n", returncode=2),
    )

    def rglob(path, pattern):
        """Neither the root nor its parent contains lock evidence."""
        assert path in {root, root.parent} and pattern == "lock.json"
        return iter(())

    def which(name):
        """Look up only the Harbor CLI."""
        assert name == "harbor"
        return state.executable

    def run(command, *, capture_output, text, timeout, check):
        """Honor subprocess check semantics while enforcing this command's flags."""
        assert (
            command == ["harbor", "--version"]
            and capture_output is True
            and text is True
            and timeout == 15
        )
        if isinstance(state.result, Exception):
            raise state.result
        if check and state.result.returncode:
            raise subprocess.CalledProcessError(state.result.returncode, command)
        assert check is False
        return state.result

    monkeypatch.setattr(Path, "rglob", rglob)
    monkeypatch.setattr(shutil, "which", Mock(side_effect=which))
    run_mock = Mock(side_effect=run)
    monkeypatch.setattr(subprocess, "run", run_mock)
    assert ingest.detect_harbor_version(root) == "harbor 0.3"
    state.result = SimpleNamespace(stdout="  \n", returncode=0)
    assert ingest.detect_harbor_version(root) is None
    state.result = OSError("not executable")
    assert ingest.detect_harbor_version(root) is None
    state.executable = None
    run_mock.reset_mock()
    assert ingest.detect_harbor_version(root) is None
    run_mock.assert_not_called()


def test_record_declared_images_reports_references_in_order(monkeypatch):
    """A dry-run report replaces old image names with the declared references."""
    from pathlib import Path
    from unittest.mock import Mock

    task_dir = Path("/dataset/task")
    outcome = SimpleNamespace(images=["stale"])

    def declared(path):
        """Return only this task's reference and role pairs."""
        assert path == task_dir
        return [("agent:1", "agent"), ("verify:2", "verifier")]

    reader = Mock(side_effect=declared)
    monkeypatch.setattr(ingest, "_declared_images", reader)
    ingest._record_declared_images(task_dir, outcome)
    assert outcome.images == ["agent:1", "verify:2"]
    reader.assert_called_once_with(task_dir)
