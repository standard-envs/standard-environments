"""Checks of the system design page (okf/diagrams/system-design.html): its map, wrapper
and label placement."""

from __future__ import annotations

import math
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

_Tag = tuple[str, dict[str, str], str]


class _PageTags(HTMLParser):
    """Collect a page's tags in source order as a browser reads them, each with the
    text that follows it."""

    def __init__(self) -> None:
        """Start with no tags read."""
        super().__init__()
        self.tags: list[_Tag] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Keep the tag and its attributes; the first of a repeated name wins."""
        first: dict[str, str] = {}
        for name, value in attrs:
            first.setdefault(name, value or "")
        self.tags.append((tag, first, ""))

    def handle_endtag(self, tag: str) -> None:
        """Keep a closing tag as `/name`."""
        self.tags.append((f"/{tag}", {}, ""))

    def handle_data(self, data: str) -> None:
        """Add text, entities decoded, to the tag it follows."""
        if self.tags:
            name, attrs, text = self.tags[-1]
            self.tags[-1] = (name, attrs, text + data)


def _page_tags(page: str) -> list[_Tag]:
    """Read every tag of a page in source order: its name (`/name` when closing), its
    attributes and the text up to the next tag."""
    parser = _PageTags()
    parser.feed(page)
    parser.close()
    return parser.tags


def _view_width(view_box: str) -> float | None:
    """Width of a viewBox wherever its corner sits, or None when SVG would not draw it.
    Its ASCII numbers may take a sign, fraction or exponent."""
    # SVG 1.1's <number> needs a digit after a decimal point, so "1280." is refused;
    # only transform's own grammar takes it.
    num = r"([+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
    ws = r"[ \t\r\n]"
    sep = rf"(?:{ws}+,?{ws}*|,{ws}*)"
    view = re.fullmatch(rf"{ws}*{num}{sep}{num}{sep}{num}{sep}{num}{ws}*", view_box)
    if not view:
        return None
    x, y, width, height = (float(number) for number in view.groups())
    finite = all(math.isfinite(number) for number in (x, y, width, height))
    return width if finite and width > 0 and height > 0 else None


def _system_design_page() -> tuple[str, list[tuple[str, str]], list[_Tag], float]:
    """Load the system design page, its flat CSS rules, the tags inside its map (the
    `<svg>` inside the `.scroll` box) and the map's viewBox width."""
    repo = Path(__file__).parents[2]
    page = (repo / "okf/diagrams/system-design.html").read_text(encoding="utf-8")
    rules = re.findall(r"^\s*([^{}@\n]+?)\s*\{([^{}]*)\}", page, re.MULTILINE)
    tags = _page_tags(page)
    (start,) = [
        at + 1
        for at, (name, attrs, _text) in enumerate(tags)
        if name == "div" and "scroll" in attrs.get("class", "").split()
    ]
    end = next(at for at in range(start, len(tags)) if tags[at][0] == "/svg")
    view_width = _view_width(tags[start][1].get("viewbox", ""))
    assert tags[start][0] == "svg" and view_width is not None, tags[start]
    return page, rules, tags[start + 1 : end], view_width


def test_okf_view_width_takes_only_viewboxes_svg_accepts() -> None:
    """Single commas, spaces and newlines split viewBox numbers, which may carry a sign,
    fraction or exponent; a viewBox SVG ignores or draws nothing from gets None."""
    for view_box in (
        "0 0 1280 520",
        "0,0,1280,520",
        " 0, 0 ,1280\n520 ",
        "0 0 1.28e3 520",
        "-0 +0 128E1 5.2e2",
        "0 0 .128e4 520",
        "10 0 1280 520",
        "-10 5.5 1280 520",
    ):
        assert _view_width(view_box) == 1280, view_box
    for view_box in (
        "0,,0,1280,520",
        "0 0 1280",
        "0 0 1280 , , 520",
        "0 0 1.2.8 520",
        "0 0 1280e 520",
        "0 0 -1280 520",
        "0 0 1280 0",
        "1e999 0 1280 520",
        "٠ 0 1280 520",
        "0 0 1280 520",
        "0 0 1280 1e999",
        "0 0 1280. 520",
    ):
        assert _view_width(view_box) is None, view_box


def test_okf_page_tags_read_past_a_quoted_greater_than() -> None:
    """A `>` inside a quoted attribute value ends no tag, so the attributes after it
    still reach the system design page tests."""
    tags = _page_tags('<text data-note="a > b" class="lbl" x="4">judge</text>')
    assert tags == [
        ("text", {"data-note": "a > b", "class": "lbl", "x": "4"}, "judge"),
        ("/text", {}, ""),
    ]


def test_okf_system_design_map_fits_its_wrapper() -> None:
    """The map never narrows below its viewBox, and the page wrapper holds it
    with the scroll box's padding and borders at every window width."""
    _page, rules, _drawing, view_width = _system_design_page()
    # A viewBox unit draws at 1px or more only while the map never narrows below it.
    (fit,) = [body for selector, body in rules if selector == ".scroll svg"]
    min_width = re.search(r"min-width:\s*([\d.]+)px", fit)
    assert min_width is not None and float(min_width[1]) >= view_width
    # `.wrap` must fit the SVG's minimum width plus the scroll box's padding and borders
    # (section and figure add no margin), or the map scrolls sideways at every width.
    (wrap,) = [body for selector, body in rules if selector == ".wrap"]
    (box,) = [body for selector, body in rules if selector == ".scroll"]
    max_width = re.search(r"max-width:\s*([\d.]+)px", wrap)
    padding = re.search(r"padding:([^;]+)", box)
    border = re.search(r"border:\s*([\d.]+)px", box)
    assert max_width is not None and padding is not None and border is not None
    sides = [float(px) for px in re.findall(r"([\d.]+)px", padding[1])]
    assert len(sides) == len(padding[1].split()), padding[1]
    right = sides[1] if len(sides) > 1 else sides[0]
    left = sides[3] if len(sides) == 4 else right
    needed = float(min_width[1]) + right + left + 2 * float(border[1])
    assert float(max_width[1]) >= needed, (max_width[1], needed)


def test_okf_system_design_map_keeps_label_floor() -> None:
    """No label on the system design map draws under 12px."""
    _page, rules, drawing, _view_width = _system_design_page()
    labels = [attrs for name, attrs, _text in drawing if name == "text"]
    assert labels
    # A rule reaches a label when a selector ends in `text`, or in classes and an id the
    # label carries with no other element named (`.s`, `svg text.s`, `#key`).
    reach: list[tuple[set[str], str]] = []
    for selector, body in rules:
        for part in selector.split(","):
            last = re.split(r"[\s>+~]+", part.strip())[-1]
            last = re.sub(r"::?[\w-]+(\([^)]*\))?|\[[^\]]*\]", "", last)
            shape = re.fullmatch(r"([\w*-]*)((?:[.#][\w-]+)*)", last)
            if shape and shape[1] in {"", "*", "text"} and (shape[1] or shape[2]):
                names = set(re.findall(r"[.#][\w-]+", shape[2]))
                reach += [
                    (names, size) for size in re.findall(r"font-size:([^;]+)", body)
                ]
    for attrs in labels:
        assert attrs.get("class") and not {"font-size", "style"} & attrs.keys(), attrs
        own = {f".{name}" for name in attrs["class"].split()}
        own |= {f"#{attrs['id']}"} if "id" in attrs else set()
        sizes = [size.strip() for names, size in reach if names <= own]
        assert sizes, attrs
        # Even a size a more specific rule overrides must clear 12px: a label that
        # loses the override (a renamed class, a dropped rule) falls back to it.
        for size in sizes:
            px = re.fullmatch(r"([\d.]+)px", size)
            assert px is not None and float(px[1]) >= 12, (attrs, size)


def test_okf_system_design_scroll_boxes_take_keyboard_focus() -> None:
    """Each box on the system design page that scrolls sideways takes keyboard
    focus under its own section heading's name."""
    page, rules, _drawing, _view_width = _system_design_page()
    # Safari leaves a scroll box out of the tab order unless it carries tabindex; it is
    # a group, since its named section is already the landmark a region would repeat.
    tags = _page_tags(page)
    # A browser names a box after the first element with its id, so ids must be unique.
    ids = [attrs["id"] for _n, attrs, _t in tags if attrs.get("id")]
    assert len(ids) == len(set(ids)), sorted({i for i in ids if ids.count(i) > 1})
    where = {
        attrs["id"]: at for at, (_n, attrs, _t) in enumerate(tags) if attrs.get("id")
    }
    scrollers = {
        part.strip()[1:]
        for selector, body in rules
        if re.search(r"overflow(?:-x)?:\s*(?:auto|scroll)", body)
        for part in selector.split(",")
        if re.fullmatch(r"\.[\w-]+", part.strip())
    }
    assert scrollers
    found: set[str] = set()
    sections: list[tuple[str | None, int]] = []
    for at, (name, attrs, _text) in enumerate(tags):
        if name == "/section":
            named, start = sections.pop()
            assert named is None or start < where.get(named, -1) < at, named
            continue
        if name == "section":
            sections.append((attrs.get("aria-labelledby"), at))
            continue
        box = (
            set(attrs.get("class", "").split()) & scrollers if name == "div" else set()
        )
        if box:
            found |= box
            heading = attrs.get("aria-labelledby")
            assert attrs.get("tabindex") == "0" and attrs.get("role") == "group", attrs
            assert heading is not None and heading in where, attrs
            assert sections and heading == sections[-1][0], attrs
    assert found == scrollers


def _edge_segments(path: str) -> list[tuple[float, float, float, float]]:
    """Boxes of an edge path's runs: only M, H and V, each with exactly its numbers,
    and at least one run, so a run this reader would skip fails instead."""
    assert set(re.findall(r"[A-Za-z]", path)) <= {"M", "H", "V"}, path
    x = y = 0.0
    segments = []
    for move, value in re.findall(r"([MHV])([^MHV]*)", path):
        # The page supplies 19 literal edge paths; all are fully consumed, with
        # no runtime or generated input supplying other paths to this check.
        to = [float(v) for v in re.findall(r"-?[\d.]+", value)]
        assert len(to) == (2 if move == "M" else 1), path
        if move == "M":
            x, y = to
            continue
        nx, ny = (to[0], y) if move == "H" else (x, to[0])
        segments.append((min(x, nx), min(y, ny), max(x, nx), max(y, ny)))
        x, y = nx, ny
    assert segments, path
    return segments


def test_okf_edge_segments_refuse_a_run_they_would_skip() -> None:
    """H and V take one number, M two, and a path needs a run, so a repeated or
    missing number or an empty edge fails instead of hiding a run from the check."""
    assert _edge_segments("M0 0 H100 V50") == [(0, 0, 100, 0), (100, 0, 100, 50)]
    for path in ("M0 0 H100 200 V50", "M0 0 V", "M0 H100", "", "M0 0"):
        with pytest.raises(AssertionError):
            _edge_segments(path)


def _label_collisions(
    drawing: list[_Tag], css: dict[str, str]
) -> list[tuple[str, str, tuple[float, float, float, float]]]:
    """List each (text, arrow, segment) where a label or heading touches an arrow its
    `data-arrow` does not name; each arrow is named once and each label names one."""

    def number(classes: list[str], prop: str) -> float:
        """Read `prop` from the class rules, the most specific (`.lbl.run`) winning."""
        value = 0.0
        for depth in range(1, len(classes) + 1):
            rule = css.get("." + ".".join(classes[:depth]), "")
            found = re.search(rf"\b{prop}:\s*([\d.]+)", rule)
            value = float(found[1]) if found else value
        return value

    edges: dict[str, tuple[float, list[tuple[float, float, float, float]]]] = {}
    marks: list[tuple[str, float, tuple[float, float, float, float], str | None]] = []
    for name, attrs, text in drawing:
        classes = attrs.get("class", "").split()
        if name == "path" and classes[:1] == ["edge"]:
            arrow = attrs.get("data-arrow", "")
            assert arrow and arrow not in edges, attrs
            segments = _edge_segments(attrs["d"])
            edges[arrow] = (number(classes, "stroke-width") / 2, segments)
            continue
        if name != "text" or classes[:1] not in (["h"], ["lbl"]):
            continue
        size = number(classes, "font-size")
        # Widths of 0.38em (narrow), 0.78em (capitals, digits, m, w) and 0.58em bound
        # Chromium's measure of every label here, overestimating by at most 21%.
        thin = "iIljft r.,:;'|!()[]-·/"
        narrow = sum(c in thin for c in text)
        wide = sum(
            c not in thin and (c.isupper() or c.isdigit() or c in "mw@%&") for c in text
        )
        em = 0.38 * narrow + 0.78 * wide + 0.58 * (len(text) - narrow - wide)
        width = (em + len(text) * number(classes, "letter-spacing")) * size
        shift = {"middle": width / 2, "end": width}.get(
            attrs.get("text-anchor", ""), 0.0
        )
        left, base = float(attrs["x"]) - shift, float(attrs["y"])
        box = (left, base - size, left + width, base + size / 4)
        halo = number(classes, "stroke-width") / 2 if classes[0] == "lbl" else 0.0
        # A label is exempt only from the arrow it names; source order does not say.
        # Review finding shown invalid: a label moved onto another arrow still collides.
        # Its `data-arrow` stays trusted: neither order nor distance says which arrow a
        # label is for (`replicates` is nearer `ingest`).
        own = attrs.get("data-arrow", "") if classes[0] == "lbl" else None
        marks.append((text, halo, box, own))
    assert edges and marks
    assert all(own is None or own in edges for _t, _h, _b, own in marks), marks
    collisions = []
    for text, halo, box, own in marks:
        for arrow, (line, segments) in edges.items():
            if arrow == own:
                continue
            for seg in segments:
                dx = max(0.0, seg[0] - box[2], box[0] - seg[2])
                dy = max(0.0, seg[1] - box[3], box[1] - seg[3])
                if math.hypot(dx, dy) <= halo + line:
                    collisions.append((text, arrow, seg))
    return collisions


def test_okf_system_design_map_keeps_labels_clear_of_other_arrows() -> None:
    """No arrow label or group heading on the system design map touches an arrow's
    line, except the arrow the label's `data-arrow` names."""
    page, _rules, drawing, _view_width = _system_design_page()
    css = dict(re.findall(r"^(\.[\w.]+) \{([^}]*)\}", page, re.MULTILINE))
    assert _label_collisions(drawing, css) == []


def test_okf_label_exemption_follows_the_named_arrow_not_the_source_order() -> None:
    """An unrelated arrow drawn after a label's own arrow and before the label still
    collides with the label, and a label that names no drawn arrow is refused."""
    css = {".edge": "stroke-width: 2", ".lbl": "font-size: 12px; stroke-width: 0"}
    # Arrow `a` is clear of the label; arrow `b` crosses the label and is drawn after
    # `a` and before the label.
    arrows = (
        '<path class="edge" data-arrow="a" d="M0 0 H100"/>'
        '<path class="edge" data-arrow="b" d="M0 60 H200"/>'
        '<text class="lbl" data-arrow="a" x="100" y="60" '
        'text-anchor="middle">calls</text>'
    )
    found = _label_collisions(_page_tags(arrows), css)
    assert [(text, arrow) for text, arrow, _seg in found] == [("calls", "b")]
    with pytest.raises(AssertionError):
        _label_collisions(
            _page_tags(arrows.replace('"lbl" data-arrow="a"', '"lbl" data-arrow="z"')),
            css,
        )
