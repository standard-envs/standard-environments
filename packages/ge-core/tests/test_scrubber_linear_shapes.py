"""The JWT and PEM shapes are searched in linear time and still find the exact spans
their policy patterns find, in the scrubber, the cut finder and partial matching."""

from __future__ import annotations

import random
import re

import pytest
import regex
from secret_scan_support import grows_linearly

from ge_cli_core.linear_shapes import LinearShape, linear_shape
from ge_cli_core.scrub_cuts import before_open_match
from ge_cli_core.scrubber import SHAPES, scrub

_PIECES = (
    "eyJ",
    "eyJabcdefgh.abcdefgh.abcdefgh",
    "-",
    ".",
    "abcdefgh",
    "x",
    " ",
    "\n",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----",
    "-----END RSA PRIVATE KEY-----",
    "-----END ",
    "PRIVATE KEY-----",
    "-----",
    "é",
)
_LINEAR = {name: shape for name, shape in SHAPES if isinstance(shape, LinearShape)}


def _texts(count: int) -> list[str]:
    """Seeded strings built from the pieces these two shapes start, stop and fail on."""
    rng = random.Random(2026_11_21)
    return ["".join(rng.choices(_PIECES, k=rng.randint(0, 40))) for _ in range(count)]


def test_both_quadratic_shapes_are_searched_linearly():
    """The policy's two quadratic shapes, and only they, take the linear search."""
    assert sorted(_LINEAR) == ["oauth-jwt", "private-key"]


@pytest.mark.parametrize("name", ["oauth-jwt", "private-key"])
def test_a_linear_shape_finds_and_masks_exactly_what_its_pattern_does(name):
    """Every match, `search`, `fullmatch` and `sub` agree with the plain pattern."""
    shape = _LINEAR[name]
    plain = re.compile(shape.pattern, re.ASCII)
    for text in _texts(4000):
        assert [m.span() for m in shape.finditer(text)] == [
            m.span() for m in plain.finditer(text)
        ], text
        assert [m.span() for m in shape.finditer(text, -3)] == [
            m.span() for m in plain.finditer(text, -3)
        ], text
        found, expected = shape.search(text), plain.search(text)
        assert (found and found.span()) == (expected and expected.span()), text
        assert bool(shape.fullmatch(text)) == bool(plain.fullmatch(text)), text
        assert shape.sub("[x]", text) == plain.sub("[x]", text), text


@pytest.mark.parametrize("name", ["oauth-jwt", "private-key"])
def test_a_linear_shape_over_a_unicode_pattern_finds_what_the_pattern_does(name):
    """Alert-triage compiles without `re.ASCII`, where `\\b` counts `é` as a word."""
    plain = re.compile(_LINEAR[name].pattern)
    shape = linear_shape(name, plain)
    for text in _texts(4000) + ["éeyJ-eyJaaaaaaaa.bbbbbbbb.cccccccc"]:
        assert shape.sub("[x]", text) == plain.sub("[x]", text), text


@pytest.mark.parametrize("name", ["oauth-jwt", "private-key"])
def test_a_linear_shape_finds_the_same_partial_matches_as_the_regex_module(name):
    """The cut finder's partial matches, open at the text's end, are unchanged; it
    skips empty ones, which a linear shape does not report."""
    pattern = regex.compile(_LINEAR[name].pattern, regex.ASCII)
    shape = linear_shape(name, pattern)
    for text in _texts(4000) + ["x -----BEG", "a eyJ", "e", "-----BEGIN RSA PRIV"]:
        assert [(m.span(), m.partial) for m in shape.finditer(text, partial=True)] == [
            (m.span(), m.partial)
            for m in pattern.finditer(text, partial=True)
            if m.start() < m.end()
        ], text


@pytest.mark.parametrize("unit", ["eyJ-", "-----BEGIN RSA PRIVATE KEY-----\n"])
def test_hostile_text_scrubs_in_linear_time(unit):
    """2026-11-21 (PR 2568, Greptile): on main 256 KiB of these took 7.6 s to scrub
    and 8 to 53 s to cut, holding the GIL; linear search takes about 20 ms."""

    def work(size: int) -> None:
        """Scrub and cut *size* bytes of the repeated unit."""
        text = unit * (size // len(unit))
        scrub(text)
        before_open_match(text, len(text))

    assert grows_linearly(work, 32 * 1024)
