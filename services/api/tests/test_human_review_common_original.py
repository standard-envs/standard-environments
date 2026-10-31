"""Complete Original equality across retained assets and display rebuilds."""

import hashlib
import json
import struct
import sys
import zlib
from pathlib import PurePosixPath
from uuid import uuid4

import pytest
import sqlalchemy as sa
from human_review_artifact_fixtures import (
    review_session_factory,
    use_review_request_sessions,
)
from test_human_reviews import DESCRIPTOR, OWNER, _cohort

from ge_api.db.tables import Trial
from ge_api.db.tables.human_reviews import HumanReviewCollection, HumanReviewSample
from ge_api.services import human_review_artifacts as artifacts
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_api.testing import as_user
from ge_core.human_review import ReviewDescriptor

_NATIVE_PREPARE = artifacts.prepare_trial_review_artifacts


@pytest.fixture
async def session(isolated_engine):
    """Commit setup only within the fixture-managed owned physical database."""
    async with review_session_factory(isolated_engine)() as writer:
        yield writer


@pytest.fixture(autouse=True)
def _request_sessions(api_app, session):
    """Keep native wrapper lifecycle real without changing the suite-wide fixture."""
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )


def _digest(payload):
    """Hash the complete native evidence payload."""
    return hashlib.sha256(payload).hexdigest()


def _png(red):
    """Encode a complete one-pixel RGB PNG with a visible color difference."""

    def chunk(kind, body):
        """Encode one PNG chunk including its checksum."""
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes((0, red, 0, 0))))
        + chunk(b"IEND", b"")
    )


def _retained(tmp_path, name, original, revised, extras):
    """Write complete retained bytes with authentic provenance and Harbor mapping."""
    descriptor = ReviewDescriptor.model_validate(DESCRIPTOR)
    trial = tmp_path / name
    suffix = PurePosixPath(descriptor.artifact_root).relative_to("/logs/artifacts")
    output = trial / "artifacts/retention-root" / suffix
    output.mkdir(parents=True)
    payloads = {
        descriptor.original: original.encode(),
        descriptor.revised: revised.encode(),
        descriptor.changes: b'{"explanation":"Retained revision"}',
        descriptor.completion: json.dumps(
            {descriptor.completion_field: descriptor.completion_values[0]}
        ).encode(),
        **extras,
    }
    payloads[descriptor.provenance] = json.dumps(
        {
            "version": 1,
            "task_id": "generic/task",
            "sources": [],
            "baseline_sha256": _digest(payloads[descriptor.original]),
            "output_sha256": {path: _digest(body) for path, body in payloads.items()},
        }
    ).encode()
    for path, body in payloads.items():
        target = output / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    (trial / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {
                    "source": "/logs/artifacts",
                    "destination": "artifacts/retention-root",
                    "type": "directory",
                    "status": "ok",
                    "service": None,
                    "exclude": [],
                }
            ]
        )
    )
    (trial / "result.json").write_text(
        json.dumps(
            {
                "finished_at": "2026-10-30T13:00:00Z",
                "agent_result": {},
            }
        )
    )
    return ResolvedTrialArtifacts(uuid4(), trial, trial.parent, "codex")


async def _bind_retained_preparation(session, task_id, monkeypatch, sources):
    """Keep the production wrapper around exact local retained source locations."""
    trial_ids = list(
        await session.scalars(
            sa.select(Trial.trial_id)
            .where(Trial.task_id == task_id)
            .order_by(Trial.trial_id)
        )
    )
    assert len(trial_ids) == len(sources) == 2
    selected = dict(zip(trial_ids, sources, strict=True))

    async def resolve(_session, _principal, trial_id, **_options):
        """Substitute only storage location after the cohort's real source checks."""
        return selected[trial_id]

    monkeypatch.setattr(artifacts, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(artifacts, "prepare_trial_review_artifacts", _NATIVE_PREPARE)


@pytest.mark.parametrize("asset", ["css", "svg", "raster"])
async def test_same_html_with_different_original_dependencies_cannot_form_cohort(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, asset
):
    """Common HTML is insufficient when embedded passive Original bytes differ."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    original, choices = {
        "css": (
            '<link rel="stylesheet" href="sheet.css"><p>Before</p>',
            [
                {"sheet.css": b"p{color:red}"},
                {"sheet.css": b"p{color:blue}"},
            ],
        ),
        "svg": (
            '<img src="chart.svg"><p>Before</p>',
            [
                {
                    "chart.svg": (
                        b'<svg xmlns="http://www.w3.org/2000/svg">'
                        b'<rect width="1" height="1" fill="red"/></svg>'
                    )
                },
                {
                    "chart.svg": (
                        b'<svg xmlns="http://www.w3.org/2000/svg">'
                        b'<rect width="1" height="1" fill="blue"/></svg>'
                    )
                },
            ],
        ),
        "raster": (
            '<img src="pixel.png"><p>Before</p>',
            [
                {"pixel.png": _png(0)},
                {"pixel.png": _png(255)},
            ],
        ),
    }[asset]
    sources = [
        _retained(tmp_path, f"candidate-{index}", original, "<p>After</p>", extras)
        for index, extras in enumerate(choices)
    ]
    descriptor = ReviewDescriptor.model_validate(DESCRIPTOR)
    prepared = [
        artifacts.prepare_review_artifacts(source, descriptor) for source in sources
    ]
    assert prepared[0].baseline_sha256 == prepared[1].baseline_sha256
    assert (
        prepared[0].document_sha256["original"]
        != prepared[1].document_sha256["original"]
    )
    await _bind_retained_preparation(session, task_id, monkeypatch, sources)
    response = await client.post(
        f"/run-groups/{group_id}/human-review/{task_id}/prepare", headers=as_user(OWNER)
    )
    assert response.status_code == 409, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(HumanReviewSample))
        == 0
    )


@pytest.mark.parametrize("different_raw_original", [False, True])
async def test_common_rendered_original_does_not_require_identical_revised_assets(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
    different_raw_original,
):
    """Revised-only dependencies may differ, but raw Original equality still applies."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    sources = [
        _retained(
            tmp_path,
            "a",
            "<p>Before</p>",
            '<img src="revision.png">',
            {"revision.png": _png(0)},
        ),
        _retained(
            tmp_path,
            "b",
            '<p onclick="ignored()">Before</p>'
            if different_raw_original
            else "<p>Before</p>",
            '<img src="revision.png">',
            {"revision.png": _png(255)},
        ),
    ]
    descriptor = ReviewDescriptor.model_validate(DESCRIPTOR)
    prepared = [
        artifacts.prepare_review_artifacts(source, descriptor) for source in sources
    ]
    assert (
        prepared[0].document_sha256["original"]
        == prepared[1].document_sha256["original"]
    )
    assert (
        prepared[0].document_sha256["revised"] != prepared[1].document_sha256["revised"]
    )
    await _bind_retained_preparation(session, task_id, monkeypatch, sources)
    response = await client.post(
        f"/run-groups/{group_id}/human-review/{task_id}/prepare", headers=as_user(OWNER)
    )
    assert response.status_code == (409 if different_raw_original else 200), (
        response.text
    )
    if not different_raw_original:
        assert response.json()["state"] == "ready"
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(HumanReviewSample)
            )
            == 2
        )


@pytest.mark.parametrize("different_css", [False, True])
async def test_policy_rebuild_requires_common_new_original_without_rewriting_history(
    client,
    session,
    users,
    monkeypatch,
    bundle_storage,
    api_app,
    tmp_path,
    different_css,
):
    """A policy rebuild compares its own cohort and keeps the prior frozen samples."""
    _, group_id, task_id, _ = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    original = '<link rel="stylesheet" href="sheet.css"><p>Before</p>'
    sources = [
        _retained(
            tmp_path, "a", original, "<p>After A</p>", {"sheet.css": b"p{color:red}"}
        ),
        _retained(
            tmp_path,
            "b",
            original,
            "<p>After B</p>",
            {
                "sheet.css": b"p{color:blue}" if different_css else b"p{color:red}",
            },
        ),
    ]
    # The function's defining module supports both published59dd and extracted R5.
    renderer = sys.modules[artifacts._render_documents.__module__]
    native_css = renderer._css

    def old_css(_source, _notices, depth=0):
        """Model a previous passive policy that removed all authored styles."""
        return ""

    monkeypatch.setattr(renderer, "_css", old_css)
    await _bind_retained_preparation(session, task_id, monkeypatch, sources)
    path = f"/run-groups/{group_id}/human-review/{task_id}"
    initial = await client.post(path + "/prepare", headers=as_user(OWNER))
    assert initial.status_code == 200, initial.text
    assert initial.json()["state"] == "ready"
    old_samples = list(
        (
            await session.execute(
                sa.select(
                    HumanReviewSample.sample_id, HumanReviewSample.prepared_digest
                ).order_by(HumanReviewSample.sample_id)
            )
        ).all()
    )
    monkeypatch.setattr(renderer, "_css", native_css)
    monkeypatch.setattr(artifacts, "POLICY_VERSION", artifacts.POLICY_VERSION + "-next")
    rebuilt = await client.post(path + "/prepare", headers=as_user(OWNER))
    assert rebuilt.status_code == (409 if different_css else 200), rebuilt.text
    if not different_css:
        assert rebuilt.json()["state"] == "ready"
    saved = set(
        (
            await session.execute(
                sa.select(
                    HumanReviewSample.sample_id, HumanReviewSample.prepared_digest
                )
            )
        ).all()
    )
    assert set(old_samples) <= saved
    assert len(saved) == (2 if different_css else 4)
    assert await session.scalar(
        sa.select(sa.func.count()).select_from(HumanReviewCollection)
    ) == (1 if different_css else 2)
