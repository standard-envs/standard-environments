"""Focused retained review artifact, passive display or lifecycle contracts."""

import html
import json

from human_review_artifact_fixtures import bundle, descriptor, digest, resolved

from ge_api.services import human_review_artifacts as review
from ge_api.services import human_review_renderer as renderer


def test_document_csp_uses_supported_directives():
    """Keep the passive policy without the unsupported navigation directive."""
    document = renderer._document("<p>Review</p>")
    content = document.split('http-equiv="Content-Security-Policy" content="', 1)[1]
    policy = html.unescape(content.split('"', 1)[0])
    assert "navigate-to" not in policy
    assert policy.split("; ") == [
        "default-src 'none'",
        "script-src 'none'",
        "style-src 'unsafe-inline'",
        "img-src data:",
        "font-src 'none'",
        "connect-src 'none'",
        "media-src 'none'",
        "object-src 'none'",
        "frame-src 'none'",
        "child-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
    ]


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
    assert renderer._css_declarations(declarations, set()) == declarations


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


def test_escaped_slices_preserve_one_text_event_and_redline(tmp_path):
    """Escaping slices preserve text-projection lines and document bytes."""
    text = "é & " * 9000
    trial = tmp_path / "trial"
    bundle(trial, original="<p>" + text + "</p>", revised="<p>Changed</p>")
    prepared = review.prepare_review_artifacts(resolved(trial), descriptor())
    assert (
        "<p>" + html.escape(text, quote=False) + "</p>"
        in prepared.documents["original"]
    )
    diff = "\n".join(
        renderer.unified_diff(
            [text.strip()],
            ["Changed"],
            fromfile="Original",
            tofile="Revised",
            lineterm="",
        )
    )
    assert "<pre>" + html.escape(diff) + "</pre>" in prepared.documents["redline"]
    assert prepared.documents["redline"].count("\n") == 4
