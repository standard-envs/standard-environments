"""Credential reconstruction and accepted-attribute parity at shared rendering."""

import base64
from pathlib import PurePosixPath

import pytest
from human_review_artifact_fixtures import (
    bundle,
    descriptor,
    png_fixture,
    resolved,
)

from ge_api.services import human_review_artifacts as artifacts
from ge_api.services.run_outputs import JobOutputReference, load_stored_tree
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.scrubber import Scrubber


@pytest.mark.parametrize(
    "secret",
    [
        "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4,
        "fixtureOpaqueCredential-Z7a9q2D4m6R8",
    ],
)
@pytest.mark.parametrize("boundary", ["", "steps/final"])
@pytest.mark.parametrize("kind", ["original", "revised"])
@pytest.mark.parametrize("placement", ["html", "inline_svg", "external_svg"])
@pytest.mark.parametrize("shipped", [False, True])
@pytest.mark.asyncio
async def test_split_registered_credential_is_withheld(
    tmp_path, secret, boundary, kind, placement, shipped
):
    """Refuse a complete display when accepted text nodes reconstruct job material."""
    scrubber = Scrubber([secret])
    fragments = [secret[offset : offset + 4] for offset in range(0, len(secret), 4)]
    assert all(scrubber(fragment) == fragment for fragment in fragments)
    spans = "".join(f"<span>{fragment}</span>" for fragment in fragments)
    svg = (
        "<svg><text>"
        + "".join(f"<tspan>{fragment}</tspan>" for fragment in fragments)
        + "</text></svg>"
    )
    extras = {}
    markup = spans
    if placement == "inline_svg":
        markup = svg
    elif placement == "external_svg":
        markup = '<img src="graphic.svg">'
        extras["graphic.svg"] = svg.encode()
    assert scrubber(spans) == spans
    trial = tmp_path / "job" / "trial"
    bundle(trial, boundary=boundary, extras=extras, **{kind: markup})
    source = resolved(trial, ["final"] if boundary else None)
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        archive = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, archive.digest))
        source = ResolvedTrialArtifacts(
            source.trial_id,
            PurePosixPath("trial"),
            PurePosixPath("."),
            "codex",
            tree=tree,
        )
    with pytest.raises(artifacts.ReviewArtifactError) as error:
        artifacts.prepare_review_artifacts(source, descriptor(), scrubber=scrubber)
    assert error.value.code == "scrubbed_document"


@pytest.mark.parametrize(
    ("markup", "expected", "notices"),
    [
        (
            '<p title="first" title="second" class="kept" aria-label="one" '
            'aria-label="two" data-a="1" data-a="2">Visible</p>',
            '<p title="first" class="kept" aria-label="one" data-a="1">Visible</p>',
            (),
        ),
        (
            '<p title title="retained" aria-label aria-label="kept" '
            'data-flag data-flag="dropped" hidden hidden="dropped">Visible</p>',
            '<p title="retained" aria-label="kept" data-flag="" hidden="">Visible</p>',
            (),
        ),
        (
            '<svg viewbox="url(evil)" viewbox="0 0 10 10" viewbox="1 1 9 9">'
            '<path fill="url(evil)" fill="red" fill="blue"></path></svg>',
            '<svg viewBox="0 0 10 10" viewBox="1 1 9 9" '
            'xmlns="http://www.w3.org/2000/svg"><path fill="red"></path></svg>',
            ("Active SVG attributes were removed.",),
        ),
        (
            '<img src="data:image/svg+xml;base64,AAAA" src="pic.png" '
            'src="missing.png" alt="first" alt="second">',
            '<img src="data:image/png;base64,'
            + base64.b64encode(png_fixture()).decode()
            + '" alt="first">',
            ("Unsupported embedded image was removed.",),
        ),
        (
            '<button type="submit" type="reset" disabled hidden>Visible</button>',
            '<button hidden="" type="button" disabled="">Visible</button>',
            (),
        ),
        (
            '<p style="position:evil" style="color:red">Visible</p>',
            '<p style="">Visible</p>',
            ("Unsupported or active CSS declarations were removed.",),
        ),
    ],
)
def test_duplicate_attributes_preserve_accepted_order_and_notices(
    tmp_path, markup, expected, notices
):
    """Track only emitted attribute keys, including rejected values and SVG casing."""
    trial = tmp_path / "trial"
    bundle(trial, revised=markup, extras={"pic.png": png_fixture()})
    prepared = artifacts.prepare_review_artifacts(resolved(trial), descriptor())
    body = prepared.documents["revised"].split("<body>", maxsplit=1)[1]
    assert body == expected + "</body></html>"
    assert prepared.notices == tuple(
        sorted(
            (
                "Source and task labels in authored provenance are claims; "
                "host execution identity is authoritative.",
                *notices,
            )
        )
    )
    assert "missing.png" not in prepared.files


@pytest.mark.parametrize("placement", ["space", "head", "title", "scrubbed"])
def test_text_guard_uses_only_exact_accepted_scrubbed_data(tmp_path, placement):
    """Whitespace and ignored metadata cannot invent an accepted credential."""
    secret = "fixtureOpaqueCredential-Z7a9q2D4m6R8"
    first, second = secret[:12], secret[12:]
    markup = f"<span>{first} </span><span>{second}</span>"
    expected = first + " "
    if placement == "head":
        markup = f"<head>{first}</head><body><span>{second}</span></body>"
        expected = second
    elif placement == "title":
        markup = f"<title>{first}</title><span>{second}</span>"
        expected = second
    elif placement == "scrubbed":
        markup = f"<p>{secret}</p>"
        expected = "[redacted:credential]"
    trial = tmp_path / "trial"
    bundle(trial, revised=markup)
    prepared = artifacts.prepare_review_artifacts(
        resolved(trial), descriptor(), scrubber=Scrubber([secret])
    )
    body = prepared.documents["revised"].split("<body>", maxsplit=1)[1]
    assert expected in body
    assert secret not in prepared.documents["revised"]
