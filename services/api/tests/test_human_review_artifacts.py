"""Complete retained review reads preserve finality, scrubbing and passive rendering."""

import base64
import hashlib
import json
import logging
import shutil
import struct
import zlib
from pathlib import Path, PurePosixPath
from uuid import uuid4

import pytest

from ge_api.services import human_review_artifacts as review
from ge_api.services.human_review_images import raster_dimensions
from ge_api.services.run_outputs import JobOutputReference, load_stored_tree
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.human_review import ReviewDescriptor


def descriptor() -> ReviewDescriptor:
    """Use unrelated generic names and completion semantics across every fixture."""
    return ReviewDescriptor(
        version=1,
        method="n_way_preference",
        group_by="task_version",
        candidates="selected_trials",
        min_candidates=2,
        reveal="after_selection",
        artifact_root="/logs/artifacts/editor/final",
        original="before.htm",
        revised="after.htm",
        changes="edits.json",
        provenance="proof.json",
        completion="finished.json",
        completion_field="state",
        completion_values=("sealed",),
    )


def digest(payload: bytes) -> str:
    """Hash exact fixture bytes as native authored provenance does."""
    return hashlib.sha256(payload).hexdigest()


def bundle(
    trial,
    *,
    boundary="",
    marker="sealed",
    original="<p>Before</p>",
    revised="<p>After</p>",
    extras=None,
    retained_base="retention-root",
):
    """Write the shape Harbor retains, including an explicit container-to-member
    mapping."""
    unit = trial / boundary
    output = unit / "artifacts" / retained_base / "editor/final"
    output.mkdir(parents=True, exist_ok=True)
    payloads = {
        "before.htm": original.encode(),
        "after.htm": revised.encode(),
        "edits.json": b'{"explanation":"why"}',
        "finished.json": json.dumps({"state": marker}).encode(),
        **(extras or {}),
    }
    payloads["proof.json"] = json.dumps(
        {
            "version": 1,
            "task_id": "generic/task",
            "sources": [],
            "baseline_sha256": digest(payloads["before.htm"]),
            "output_sha256": {name: digest(body) for name, body in payloads.items()},
        }
    ).encode()
    for name, body in payloads.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    (unit / "artifacts/manifest.json").write_text(
        json.dumps(
            [
                {
                    "source": "/logs/artifacts",
                    "destination": f"artifacts/{retained_base}",
                    "type": "directory",
                    "status": "ok",
                    "service": None,
                    "exclude": [],
                }
            ]
        )
    )
    return output


def resolved(trial, steps=None) -> ResolvedTrialArtifacts:
    """Seal a native result whose ordered step records are the only boundary
    authority."""
    result = {"finished_at": "2026-10-30T13:00:00Z", "agent_result": {}}
    if steps is not None:
        result["agent_result"] = None
        result["step_results"] = [
            {"step_name": name, "agent_result": {}} for name in steps
        ]
    (trial / "result.json").write_text(json.dumps(result))
    return ResolvedTrialArtifacts(uuid4(), trial, trial.parent, "codex")


@pytest.mark.parametrize("shipped", [False, True])
@pytest.mark.parametrize("multistep", [False, True])
async def test_complete_native_mapping_local_and_stored(tmp_path, shipped, multistep):
    """Single-step, ordered multi-step and CLI-style CAS trees share the same
    resolver."""
    trial = tmp_path / "job/trial"
    steps = ["round-z", "round-a"] if multistep else None
    if multistep:
        bundle(trial, boundary="steps/round-z", revised="<p>Earlier</p>")
    output = bundle(
        trial,
        boundary="steps/round-a" if multistep else "",
        revised="<p>" + "x" * 100_000 + "Complete final tail</p>",
    )
    source = resolved(trial, steps)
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
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert "Complete final tail" in prepared.documents["revised"]
    assert "Earlier" not in prepared.documents["revised"]
    assert prepared.boundary == ("steps/round-a" if multistep else ".")
    assert prepared.files["after.htm"].raw_sha256 == digest(
        (output / "after.htm").read_bytes()
    )
    assert prepared.document_sha256["redline"] == digest(
        prepared.documents["redline"].encode()
    )
    assert "-Before" in prepared.documents["redline"]
    assert prepared.model_dump(mode="json")["boundary_evidence"]["result_sha256"]


def test_invalid_final_boundary_never_falls_back(tmp_path):
    """An earlier accepted state cannot replace a later authoritative invalid
    completion."""
    trial = tmp_path / "trial"
    bundle(trial, boundary="steps/z", marker="sealed")
    bundle(trial, boundary="steps/a", marker="invalid_handoff")
    source = resolved(trial, ["z", "a"])
    with pytest.raises(
        review.ReviewArtifactError, match="accepted completion"
    ) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_completion"


@pytest.mark.parametrize(
    "step_results",
    [[], "bad", [{"step_name": "a"}], [{"step_name": "../a", "agent_result": {}}]],
)
def test_ambiguous_or_unexecuted_boundary_refuses(tmp_path, step_results):
    """Malformed native order and a failed setup never reuse stale cumulative
    artifacts."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    (trial / "result.json").write_text(
        json.dumps({"finished_at": "sealed", "step_results": step_results})
    )
    with pytest.raises(review.ReviewArtifactError):
        review.prepare_review_artifacts(source, descriptor())


@pytest.mark.parametrize(
    "mutation", ["changed", "missing_hash", "duplicate_json", "bad_baseline"]
)
def test_provenance_is_verified_against_full_raw_bytes(tmp_path, mutation):
    """A displayed output needs exact raw hash evidence, never an agent label alone."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    provenance = json.loads((output / "proof.json").read_text())
    if mutation == "changed":
        (output / "after.htm").write_text("<p>tampered final tail</p>")
    elif mutation == "missing_hash":
        del provenance["output_sha256"]["edits.json"]
    elif mutation == "bad_baseline":
        provenance["baseline_sha256"] = "0" * 64
    else:
        (output / "proof.json").write_text('{"version":1,"version":1}')
    if mutation not in {"changed", "duplicate_json"}:
        (output / "proof.json").write_text(json.dumps(provenance))
    with pytest.raises(review.ReviewArtifactError):
        review.prepare_review_artifacts(source, descriptor())


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
@pytest.mark.parametrize(
    "record",
    ["edits.json", "proof.json", "finished.json", "result.json", "manifest.json"],
)
def test_nonfinite_json_is_rejected_before_prepared_evidence(tmp_path, number, record):
    """Every authoritative JSON record rejects nested non-finite values before CAS."""
    trial = tmp_path / "trial"
    output = bundle(
        trial,
        extras={"edits.json": ('{"nested":[{"value":' + number + "}]}").encode()}
        if record == "edits.json"
        else None,
    )
    source = resolved(trial)
    if record != "edits.json":
        target = (
            trial / "result.json"
            if record == "result.json"
            else trial / "artifacts/manifest.json"
            if record == "manifest.json"
            else output / record
        )
        value = json.loads(target.read_bytes())
        member = value[0] if isinstance(value, list) else value
        member["nonfinite"] = {"nested": [0]}
        target.write_text(
            json.dumps(value).replace('"nested": [0]', '"nested": [' + number + "]")
        )
        if record == "finished.json":
            provenance_path = output / "proof.json"
            provenance = json.loads(provenance_path.read_bytes())
            provenance["output_sha256"][record] = digest(target.read_bytes())
            provenance_path.write_text(json.dumps(provenance))
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_json"


def test_scrubbed_and_sanitized_hashes_bind_actual_display(tmp_path):
    """Secret scrubbing precedes rendering while provenance checks still use
    original bytes."""
    secret = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
    trial = tmp_path / "trial"
    output = bundle(
        trial,
        revised=f"<script>bad()</script><p>{secret}</p>",
        extras={"additional.json": b'{"refresh_token":"opaque-credential"}'},
    )
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    evidence = prepared.files["after.htm"]
    assert evidence.raw_sha256 == digest((output / "after.htm").read_bytes())
    assert evidence.raw_sha256 != evidence.scrubbed_sha256 != evidence.display_sha256
    assert secret not in json.dumps(prepared.model_dump(mode="json"))
    assert "[redacted:" in prepared.documents["revised"]
    assert any("Credential scrubbing changed" in notice for notice in prepared.notices)


def test_html_entity_decoding_cannot_restore_a_scrubbed_credential(tmp_path):
    """Decoded text and attributes are scrubbed before serialization."""
    secret = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
    encoded = secret.replace("-", "&#45;")
    trial = tmp_path / "trial"
    bundle(trial, revised=f'<p title="{encoded}">{encoded}</p>')
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    assert secret not in prepared.documents["revised"]
    assert "[redacted:" in prepared.documents["revised"]
    assert "Decoded HTML credentials were scrubbed." in prepared.notices


def test_native_article_passive_css_keeps_layout_and_chart_groups(tmp_path):
    """Retain actual native article CSS ranges, child selectors, fonts and sizing."""
    css = (
        ":root{color-scheme:light;--fg:#0a1a2c;color:var(--fg);"
        "font-family:Avenir Next,Avenir,Segoe UI,sans-serif}"
        ".header{border-bottom:1px solid var(--rule);align-items:center;gap:18px;"
        "min-height:64px;font-size:14px;display:flex}"
        ".topics li>*{border:1px solid var(--rule);color:var(--muted);"
        "border-radius:999px;padding:2px 10px;display:inline-block}"
        ".postComments[data-astro-cid-q6k6st6t]{max-width:46rem}"
        ".panels:has(>.chart~.chart){grid-template-columns:"
        "repeat(auto-fit,minmax(19rem,1fr))}"
        ".chartPlot{container-type:inline-size}"
        "@container (width<=439px){.chartPlot svg{width:100%;height:auto}}"
        "@media (width<=850px){.header{flex-wrap:wrap;line-height:1.6}}"
    )
    trial = tmp_path / "trial"
    markup = (
        f"<style>{css}</style><header class='header'><nav><a href='/'>Read</a>"
        "</nav></header><section class='postComments' data-astro-cid-q6k6st6t>"
        "Scoped context</section><div class='chartPlot'><svg viewBox='0 0 10 10'>"
        "<rect width='10' height='10'/></svg></div>"
    )
    bundle(trial, revised=markup)
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    display = prepared.documents["revised"]
    for fragment in (
        "font-family:Avenir Next,Avenir,Segoe UI,sans-serif",
        "display:flex",
        "border-radius:999px",
        "line-height:1.6",
        "container-type:inline-size",
        "@media (width<=850px)",
        "@container (width<=439px)",
        ".panels:has(>.chart~.chart)",
        'data-astro-cid-q6k6st6t=""',
        "<a>Read</a>",
    ):
        assert fragment in display
    assert "href=" not in display
    assert "Unsupported stylesheet syntax was removed." not in prepared.notices


def test_passive_hyphenated_layout_properties_survive_sanitization():
    """Formatting an allowlist cannot split valid layout property names into tokens."""
    declarations = (
        "background-color:red;border-radius:4px;grid-area:content;"
        "grid-column-start:1;line-height:1.6;margin-right:8px;transform-origin:center"
    )
    assert review._css_declarations(declarations, set()) == declarations


def test_html_head_title_stays_metadata_and_svg_title_stays_graphic(tmp_path):
    """HTML metadata cannot leak into visible body text or the mechanical redline."""
    trial = tmp_path / "trial"
    markup = (
        "<html><head><title>Metadata &amp; title</title><meta name='description' "
        "content='Hidden description'><style>p{color:red}</style>"
        "<link rel='stylesheet' href='head.css'></head><body>"
        "<p>Visible</p><svg><title>Graphic label</title><rect width='1'/></svg>"
        "</body></html>"
    )
    bundle(
        trial,
        original=markup.replace("Metadata", "Old metadata"),
        revised=markup,
        extras={"head.css": b"p{font-weight:600}"},
    )
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    display = prepared.documents["revised"]
    head, body = display.split("<body>", maxsplit=1)
    assert "<title>Metadata &amp; title</title>" in head
    assert "Metadata" not in body and "Hidden description" not in body
    assert "<title>Graphic label</title>" in body
    assert "color:red" in display
    assert "font-weight:600" in display
    assert "metadata" not in prepared.documents["redline"].lower()


def test_hidden_native_header_button_stays_hidden_and_inert(tmp_path):
    """Preserve hidden button wrappers and their passive SVG control layout."""
    trial = tmp_path / "trial"
    markup = (
        "<style>.themeToggle[hidden]{display:none}.themeIcon{width:18px;"
        "height:18px;display:none}</style><button class='themeToggle' hidden "
        "data-theme-toggle type='submit' form='foreign' formaction='https://evil' "
        "onclick='evil()'><svg class='themeIcon' viewBox='0 0 24 24'>"
        "<circle cx='12' cy='12' r='4'/></svg></button><p>Visible</p>"
    )
    bundle(trial, revised=markup)
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    display = prepared.documents["revised"]
    assert '<button class="themeToggle" hidden="" data-theme-toggle=""' in display
    assert 'type="button" disabled=""' in display
    assert "display:none" in display and "width:18px" in display
    assert "</button><p>Visible</p>" in display
    for forbidden in ("https://evil", "onclick", "formaction", 'type="submit"'):
        assert forbidden not in display


def test_safe_html_css_svg_and_relative_assets(tmp_path):
    """Reconstructed markup retains passive graphics and local CSS without authored
    authority."""
    trial = tmp_path / "trial"
    markup = """<link rel="stylesheet" href="sheet.css"><style>@import url(https://evil/x);p{color:red}
    @media(max-width:600px){p{font-size:16px}}</style>
    <form action="https://evil"><input name="secret">
    <a href="https://evil" target="_top">Read</a><img src="chart.svg"><img src="https://evil/image">
    <p aria-x"onmouseover="alert(1)" aria-label="Safe">Accessible</p>
    <div hidden>Hidden context</div><details open><summary>Expanded</summary></details>
    <svg viewBox="0 0 10 10" onload="alert(1)"><rect width="5" fill="red"/>
    <foreignObject><div>bad</div></foreignObject>
    <use href="https://evil/svg"/></svg><p onclick="evil()" style="background:url(https://evil);color:blue">Visible</p>
    <script>document.cookie</script><iframe srcdoc="bad"></iframe></form>"""
    extras = {
        "sheet.css": b"p{font-weight:600;background-image:url(https://evil/css)}",
        "chart.svg": (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
            b'<circle r="4"/><script>evil()</script></svg>'
        ),
    }
    bundle(trial, revised=markup, extras=extras)
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    display = prepared.documents["revised"]
    for forbidden in (
        "<script",
        "<iframe",
        "<form",
        "<input",
        "<use",
        "foreignobject",
        "onclick",
        "onmouseover",
        "onload",
        "https://evil",
        "document.cookie",
    ):
        assert forbidden not in display.lower()
    assert 'viewBox="0 0 10 10"' in display
    assert "data:image/svg+xml;base64," in display
    assert "font-weight:600" in display and "@media" in display
    assert 'hidden=""' in display and 'open=""' in display
    assert "chart.svg" in prepared.files and "sheet.css" in prepared.files
    assert (
        prepared.files["chart.svg"].raw_sha256
        != prepared.files["chart.svg"].display_sha256
    )
    assert "default-src &#x27;none&#x27;" in display
    assert prepared.notices


@pytest.mark.parametrize(
    "reference",
    [
        "../secret.svg",
        "/host/private.svg",
        "file:///etc/passwd",
        "a%2fb.svg",
        "a\\b.svg",
    ],
)
def test_asset_references_cannot_escape_root(tmp_path, reference):
    """Unsafe references are visibly unsupported and never opened as host files."""
    trial = tmp_path / "trial"
    bundle(trial, revised=f'<img src="{reference}"><p>Complete</p>')
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    assert "Complete" in prepared.documents["revised"]
    assert "unsafe asset" in " ".join(prepared.notices)
    assert set(prepared.files) == {
        "before.htm",
        "after.htm",
        "edits.json",
        "proof.json",
        "finished.json",
    }


def test_symlink_and_resource_limits_are_explicit(tmp_path, monkeypatch):
    """Unsafe files and excessive content fail without returning a clipped review."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    target = tmp_path / "secret"
    target.write_text("secret")
    (output / "after.htm").unlink()
    (output / "after.htm").symlink_to(target)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "missing_artifacts"
    (output / "after.htm").unlink()
    bundle(trial, revised="<p>" + "x" * 1000 + "</p>")
    monkeypatch.setattr(review, "MAX_FILE_BYTES", 800)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"


def test_mapping_rejects_collision_failed_or_missing_records(tmp_path):
    """Container-to-retention mapping is evidence, never an assumed prefix
    transformation."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    path = trial / "artifacts/manifest.json"
    record = json.loads(path.read_text())[0]
    for records in (
        [],
        [{**record, "status": "failed"}],
        [record, {**record, "destination": "artifacts/other"}],
    ):
        path.write_text(json.dumps(records))
        with pytest.raises(review.ReviewArtifactError) as error:
            review.prepare_review_artifacts(source, descriptor())
        assert error.value.code == "invalid_mapping"


def test_repeated_asset_expansion_is_bounded_while_rendering(tmp_path, monkeypatch):
    """Bound repeated local references before they allocate excessive output."""
    trial = tmp_path / "trial"
    bundle(
        trial,
        revised='<link rel="stylesheet" href="large.css">' * 10,
        extras={"large.css": b"p{color:red}" * 20},
    )
    source = resolved(trial)
    monkeypatch.setattr(review, "MAX_DISPLAY_BYTES", 1000)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"


@pytest.mark.parametrize("corrupt", [False, True])
async def test_storage_outage_and_digest_corruption_are_distinct(
    tmp_path, monkeypatch, corrupt
):
    """Storage outages can wait while immutable evidence corruption remains invalid."""
    trial = tmp_path / "job/native"
    bundle(trial)
    source = resolved(trial)
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(trial.parent)
    tree = await load_stored_tree(JobOutputReference(None, storage, stored.digest))
    source = ResolvedTrialArtifacts(
        source.trial_id,
        PurePosixPath("native"),
        PurePosixPath("."),
        "oracle",
        tree=tree,
    )

    def unavailable(*args, **kwargs):
        """Simulate an object read failure without changing the retained manifest."""
        if corrupt:
            raise review._CorruptStoredFile("digest mismatch")
        raise review.LaneOutputUnavailable("storage offline")

    monkeypatch.setattr(storage, "open_reader", unavailable)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == (
        "invalid_evidence" if corrupt else "unavailable_artifacts"
    )


def png_fixture(width=1, height=1):
    """Build a valid tiny PNG container with controllable declared canvas dimensions."""

    def chunk(kind, body):
        """Encode a complete PNG chunk with its checksum."""
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\0\0\0\0"))
        + chunk(b"IEND", b"")
    )


def webp_header(width, height, *, extended=False, lossy=False):
    """Build RIFF header fixtures without claiming compressed image decoder validity."""

    def chunk(kind, body):
        """Encode one padded RIFF chunk."""
        return (
            kind
            + struct.pack("<I", len(body))
            + body
            + (b"\0" if len(body) & 1 else b"")
        )

    body = b""
    if extended:
        body = chunk(
            b"VP8X",
            b"\0" * 4
            + (width - 1).to_bytes(3, "little")
            + (height - 1).to_bytes(3, "little"),
        )
    if lossy:
        body += chunk(
            b"VP8 ", b"\0\0\0\x9d\x01\x2a" + struct.pack("<HH", width, height)
        )
    else:
        body += chunk(
            b"VP8L",
            b"\x2f" + ((width - 1) | ((height - 1) << 14)).to_bytes(4, "little"),
        )
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


@pytest.mark.parametrize(
    "media,payload,expected",
    [
        ("image/png", png_fixture(), (1, 1)),
        (
            "image/gif",
            base64.b64decode(
                "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
            ),
            (1, 1),
        ),
        (
            "image/jpeg",
            b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x02\x00\x03\x01\xff\xda",
            (3, 2),
        ),
        ("image/webp", webp_header(3, 2), (3, 2)),
        ("image/webp", webp_header(3, 2, lossy=True), (3, 2)),
        ("image/webp", webp_header(3, 2, extended=True), (3, 2)),
    ],
)
def test_static_raster_header_dimensions(media, payload, expected):
    """PNG, GIF, JPEG and all static WebP header variants supply bounded dimensions."""
    assert raster_dimensions(payload, media) == expected
    with pytest.raises(ValueError):
        raster_dimensions(payload[:10], media)


def test_animated_and_ambiguous_raster_headers_are_refused():
    """Reject animation canvases and conflicting frame headers before publication."""
    png = png_fixture()
    gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
    jpeg = b"\xff\xd8\xff\xc0\x00\x08\x08\x00\x02\x00\x03\x01\xff\xda"
    webp = bytearray(webp_header(3, 2, extended=True))
    webp[20] = 2
    invalid = [
        ("image/png", png[:-12] + b"\0\0\0\0acTL\0\0\0\0" + png[-12:]),
        ("image/png", png[:33] + png[8:33] + png[33:]),
        ("image/gif", gif[:-1] + gif[gif.index(b"\x2c") : -1] + b"\x3b"),
        ("image/jpeg", jpeg[:-2] + jpeg[2:-2] + jpeg[-2:]),
        ("image/webp", bytes(webp)),
    ]
    for media, payload in invalid:
        with pytest.raises(ValueError):
            raster_dimensions(payload, media)


@pytest.mark.parametrize("width,height", [(8193, 1), (4096, 4096)])
def test_raster_declared_dimensions_fail_before_browser_decode(tmp_path, width, height):
    """Small compressed files cannot bypass canvas and pixel limits."""
    trial = tmp_path / "trial"
    bundle(
        trial,
        revised='<img src="large.png">',
        extras={"large.png": png_fixture(width, height)},
    )
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(resolved(trial), descriptor())
    assert error.value.code == "resource_limit"


def test_unique_raster_pixel_budget_covers_embedded_and_retained_images(
    tmp_path, monkeypatch
):
    """Count identical image bytes once and accumulate distinct canvas budgets."""
    trial = tmp_path / "trial"
    embedded = base64.b64encode(png_fixture()).decode()
    bundle(
        trial,
        revised=f'<img src="one.png"><img src="data:image/png;base64,{embedded}">',
        extras={"one.png": png_fixture()},
    )
    source = resolved(trial)
    monkeypatch.setattr(review, "MAX_TOTAL_RASTER_PIXELS", 1)
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert prepared.documents["revised"].count("data:image/png;base64,") == 2
    bundle(
        trial,
        revised='<img src="one.png"><img src="two.png">',
        extras={"one.png": png_fixture(), "two.png": png_fixture(2, 1)},
    )
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"


@pytest.mark.parametrize("multistep", [False, True])
@pytest.mark.parametrize("shipped", [False, True])
async def test_saved_native_result_and_current_harbor_collection_writer(
    tmp_path, multistep, shipped
):
    """Saved native order and Harbor-written manifests drive local and CLI CAS reads."""
    from harbor.models.trial.artifact_manifest import ArtifactManifestEntry
    from harbor.models.trial.config import ArtifactConfig
    from harbor.trial.artifact_handler import ArtifactHandler, artifact_host_path

    fixtures = Path(__file__).parents[2] / "worker/tests/data"
    relative = (
        "harbor_multi_step_v1/two_step/task-two_step__EXZHfJC/result.json"
        if multistep
        else "harbor_topology_v1/shared_verifier/"
        "task-shared_verifier__QDrZaYB/result.json"
    )
    native_result = fixtures / relative
    result = json.loads(native_result.read_bytes())
    units = (
        ["steps/" + step["step_name"] for step in result["step_results"]]
        if multistep
        else [""]
    )
    trial = tmp_path / "job/native"
    for index, unit in enumerate(units):
        bundle(
            trial,
            boundary=unit,
            retained_base="logs/artifacts",
            revised=f"<p>Boundary {index}</p>",
        )
        artifact_dir = trial / unit / "artifacts"
        (artifact_dir / "manifest.json").unlink()
        artifact = ArtifactConfig(source="/logs/artifacts")
        host = artifact_host_path(artifact_dir, artifact)
        handler = ArtifactHandler(
            artifacts=[artifact], logger=logging.getLogger(__name__)
        )
        handler._write_manifest(
            artifact_dir,
            [
                ArtifactManifestEntry(
                    source=artifact.source,
                    destination="artifacts/"
                    + host.relative_to(artifact_dir).as_posix(),
                    type="directory",
                    status="ok",
                    exclude=[],
                )
            ],
        )
    shutil.copyfile(native_result, trial / "result.json")
    source = ResolvedTrialArtifacts(uuid4(), trial, trial.parent, "oracle")
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        stored = await storage.put_dir_layered(trial.parent)
        tree = await load_stored_tree(JobOutputReference(None, storage, stored.digest))
        source = ResolvedTrialArtifacts(
            source.trial_id,
            PurePosixPath("native"),
            PurePosixPath("."),
            "oracle",
            tree=tree,
        )
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert prepared.boundary == (units[-1] or ".")
    assert f"Boundary {len(units) - 1}" in prepared.documents["revised"]
    assert prepared.boundary_evidence["result_sha256"] == digest(
        native_result.read_bytes()
    )


def test_missing_required_member_preflights_before_bulk_reads(tmp_path, monkeypatch):
    """An omitted final required file cannot cause repeated large candidate reads."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    (output / "finished.json").unlink()
    original_read = review._read
    reads = []

    def counted_read(tree, path):
        """Record content reads separately from required-entry metadata inspection."""
        reads.append(path.as_posix())
        return original_read(tree, path)

    monkeypatch.setattr(review, "_read", counted_read)
    with pytest.raises(review.ReviewArtifactError, match="unavailable"):
        review.prepare_review_artifacts(source, descriptor())
    assert reads == ["result.json", "artifacts/manifest.json"]


def test_cohort_budget_counts_failed_and_repeated_candidate_inputs(
    tmp_path, monkeypatch
):
    """One admitted cohort cannot multiply the per-candidate byte cap by its targets."""
    from ge_api.services import human_review_execution as execution

    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    candidate_bytes = sum(
        path.stat().st_size for path in trial.rglob("*") if path.is_file()
    )
    monkeypatch.setattr(execution, "MAX_COHORT_BYTES", candidate_bytes * 2 - 1)
    budget = execution.PreparationBudget()
    token = execution.preparation_budget.set(budget)
    try:
        review.prepare_review_artifacts(source, descriptor())
        assert budget.remaining == candidate_bytes - 1
        with pytest.raises(review.ReviewArtifactError, match="cohort exceeds"):
            review.prepare_review_artifacts(source, descriptor())
        assert 0 <= budget.remaining < candidate_bytes - 1
    finally:
        execution.preparation_budget.reset(token)


async def test_cancelled_executor_keeps_retained_storage_until_thread_exits(
    monkeypatch,
):
    """Request cancellation cannot close a provider tree while its executor reads it."""
    import asyncio
    import threading
    from types import SimpleNamespace

    started, release, exited = (threading.Event() for _ in range(3))
    closed = False

    async def close():
        """Expose cleanup order without using any provider or artifact service."""
        nonlocal closed
        closed = True

    async def resolve(*_args, **_kwargs):
        """Return one retained tree whose lifetime is owned by the wrapper."""
        return SimpleNamespace(aclose=close)

    async def close_session():
        """Match the transaction-free artifact wrapper's session boundary."""

    def prepare(*_args):
        """Block inside a worker thread until the test permits the read to end."""
        started.set()
        try:
            assert release.wait(timeout=5)
            assert not closed
            return "prepared"
        finally:
            exited.set()

    monkeypatch.setattr(review, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(review, "prepare_review_artifacts", prepare)
    task = asyncio.create_task(
        review.prepare_trial_review_artifacts(
            SimpleNamespace(close=close_session), None, uuid4(), descriptor()
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not closed
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not closed
    finally:
        release.set()
        assert await asyncio.to_thread(exited.wait, 2)
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert closed


def _owned_resolved(tmp_path, close):
    """Use the resolver's real reference ownership with a tracked local store."""

    class OwnedStorage(LocalFileStorage):
        """Expose an owned bucket client's close hook on complete storage behavior."""

        async def close(self):
            """Let the test observe release of the resolver-owned storage client."""
            await close()

    return ResolvedTrialArtifacts(
        uuid4(),
        PurePosixPath("trial"),
        PurePosixPath("."),
        "codex",
        reference=JobOutputReference(None, OwnedStorage(tmp_path / "cas"), owned=True),
    )


async def test_cancellation_during_session_close_releases_owned_storage_once(
    tmp_path, monkeypatch
):
    """Cleanup covers session closure and drains repeated cancellation."""
    import asyncio
    from types import SimpleNamespace

    session_closing, storage_closing, release = (asyncio.Event() for _ in range(3))
    closes = 0
    closed = False

    async def close_storage():
        """Hold owned cleanup through a second request cancellation."""
        nonlocal closes, closed
        closes += 1
        storage_closing.set()
        await release.wait()
        closed = True

    source = _owned_resolved(tmp_path, close_storage)

    async def resolve(*_args, **_kwargs):
        """Transfer one real retained reference into the preparation wrapper."""
        return source

    async def close_session():
        """Expose cancellation before the wrapper starts a worker."""
        session_closing.set()
        await asyncio.Future()

    def prepare(*_args):
        """Refuse to start bulk I/O after transaction closure was interrupted."""
        raise AssertionError("cancelled session close started artifact work")

    monkeypatch.setattr(review, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(review, "prepare_review_artifacts", prepare)
    task = asyncio.create_task(
        review.prepare_trial_review_artifacts(
            SimpleNamespace(close=close_session), None, uuid4(), descriptor()
        )
    )
    cleanup_started = asyncio.create_task(storage_closing.wait())
    try:
        await asyncio.wait_for(session_closing.wait(), timeout=2)
        task.cancel()
        await asyncio.wait_for(
            asyncio.wait({task, cleanup_started}, return_when=asyncio.FIRST_COMPLETED),
            timeout=2,
        )
        assert storage_closing.is_set(), "resolved storage was abandoned during close"
        assert closes == 1 and not closed and not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not closed and not task.done()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        cleanup_started.cancel()
        await asyncio.gather(cleanup_started, return_exceptions=True)
    assert task.cancelled()
    assert closed and closes == 1


@pytest.mark.parametrize("failure", ["none", "session", "preparation"])
async def test_resolved_storage_closes_once_on_every_preparation_exit(
    tmp_path, monkeypatch, failure
):
    """Success and either failure boundary release exactly one owned storage client."""
    from types import SimpleNamespace

    closes = 0

    async def close_storage():
        """Count the cleanup owner rather than relying on an idempotent fake close."""
        nonlocal closes
        closes += 1

    source = _owned_resolved(tmp_path, close_storage)

    async def resolve(*_args, **_kwargs):
        """Transfer the retained reference before any later await can fail."""
        return source

    async def close_session():
        """Fail only at the transaction-release boundary for its parameter case."""
        if failure == "session":
            raise RuntimeError("synthetic transaction close failure")

    def prepare(*_args):
        """Fail only inside the drained worker for its parameter case."""
        if failure == "preparation":
            raise RuntimeError("synthetic artifact preparation failure")
        return "prepared"

    monkeypatch.setattr(review, "resolve_trial_artifacts", resolve)
    monkeypatch.setattr(review, "prepare_review_artifacts", prepare)
    session = SimpleNamespace(close=close_session)
    if failure == "none":
        assert (
            await review.prepare_trial_review_artifacts(
                session, None, uuid4(), descriptor()
            )
            == "prepared"
        )
    else:
        with pytest.raises(RuntimeError, match="synthetic"):
            await review.prepare_trial_review_artifacts(
                session, None, uuid4(), descriptor()
            )
    assert closes == 1


@pytest.mark.parametrize("limit", ["MAX_FILE_BYTES", "MAX_TOTAL_BYTES"])
def test_required_preflight_uses_current_artifact_limits(tmp_path, monkeypatch, limit):
    """Runtime artifact caps reject metadata before required file reads."""
    trial = tmp_path / "trial"
    output = bundle(trial, revised="<p>" + "x" * 1000 + "</p>")
    source = resolved(trial)
    if limit == "MAX_FILE_BYTES":
        cap = (output / "after.htm").stat().st_size - 1
    else:
        cap = sum(path.stat().st_size for path in output.iterdir()) - 1
    monkeypatch.setattr(review, limit, cap)
    original = review._read
    reads = []

    def read(tree, path):
        """Distinguish initial authority reads from preflighted candidate content."""
        reads.append(path.as_posix())
        return original(tree, path)

    monkeypatch.setattr(review, "_read", read)
    with pytest.raises(review.ReviewArtifactError) as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "resource_limit"
    assert reads == ["result.json", "artifacts/manifest.json"]


@pytest.mark.parametrize("shipped", [False, True])
async def test_preparation_phases_preserve_complete_payload(tmp_path, shipped):
    """Local and CAS phases preserve full documents and every proof hash."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    original = b"<p>Before</p>"
    revised = b"<p>After</p>"
    raw_files = {path.name: path.read_bytes() for path in output.iterdir()}
    raw_result = (trial / "result.json").read_bytes()
    raw_manifest = (trial / "artifacts/manifest.json").read_bytes()
    if shipped:
        storage = LocalFileStorage(tmp_path / "cas")
        stored = await storage.put_dir_layered(trial)
        tree = await load_stored_tree(JobOutputReference(None, storage, stored.digest))
        source = ResolvedTrialArtifacts(
            source.trial_id,
            PurePosixPath("."),
            PurePosixPath("."),
            "codex",
            tree=tree,
        )
    prefix = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="'
        + review.CSP.replace("'", "&#x27;")
        + '"><meta name="referrer" content="no-referrer"></head><body>'
    )
    documents = {
        "original": prefix + original.decode() + "</body></html>",
        "revised": prefix + revised.decode() + "</body></html>",
        "redline": prefix
        + "<pre>--- Original\n+++ Revised\n@@ -1 +1 @@\n-Before\n+After</pre>"
        + "</body></html>",
    }
    expected_files = {
        name: {
            "raw_sha256": digest(payload),
            "scrubbed_sha256": digest(
                json.dumps(json.loads(payload), ensure_ascii=False).encode()
                if name.endswith(".json")
                else payload
            ),
            "display_sha256": digest(documents[kind].encode())
            if (kind := {"before.htm": "original", "after.htm": "revised"}.get(name))
            else None,
            "raw_bytes": len(payload),
        }
        for name, payload in raw_files.items()
    }
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert prepared.model_dump(mode="json") == {
        "policy_version": review.POLICY_VERSION,
        "scrub_version": review.scrub_policy_version(),
        "boundary": ".",
        "boundary_evidence": {
            "result_sha256": digest(raw_result),
            "manifest_sha256": digest(raw_manifest),
        },
        "baseline_sha256": digest(original),
        "documents": documents,
        "document_sha256": {
            name: digest(document.encode()) for name, document in documents.items()
        },
        "changes": {"explanation": "why"},
        "provenance": json.loads(raw_files["proof.json"]),
        "completion": {"state": "sealed"},
        "files": expected_files,
        "notices": [
            "Source and task labels in authored provenance are claims; "
            "host execution identity is authoritative."
        ],
    }
