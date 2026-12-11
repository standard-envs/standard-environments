"""Shared pieces of the run-analysis scripts: exit codes, the index and the registries.
Stdlib only, so every script runs under a bare `python3`."""

from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import tomllib
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_FATAL = 2

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def plugin_version() -> str:
    """This plugin's version: the app's `plugin.toml` beside `src/`, or a packed skill folder's VERSION."""
    manifest = PLUGIN_ROOT.parent / "plugin.toml"
    if manifest.is_file():
        return tomllib.loads(manifest.read_text(encoding="utf-8"))["version"]
    return (PLUGIN_ROOT / "VERSION").read_text(encoding="utf-8").strip()


INDEX_NAME = "run.json"
#: Written empty until the app stops reading it (plan PR D): it refuses a follow-up without a suggestions list.
RECOMMENDATIONS_NAME = "recommendations.json"
#: Schema version for the per-attempt invented_claim assessment (ADR-0034 H1).
INVENTED_CLAIM_SCHEMA = 1


def tools_phrase(offered: list[str] | None, called: str, recorded_as: str | None, programs: str) -> str:
    """What transcripts show agents could do, as every brief words it: the tools offered (None when not
    recorded), the ones called, what the trace recorded them as when that differs, and the programs run."""
    shown = ", ".join(offered) if offered is not None else "not recorded"
    recorded = f" (recorded as {recorded_as})" if recorded_as else ""
    return f"offered {shown}; called {called or 'none'}{recorded}; programs run: {programs or 'none'}"


class Fatal(Exception):
    """A usage or environment error: the script prints it and exits 2."""


def cli[M: Callable[..., int]](main: M) -> M:
    """Wrap a script's main so a Fatal becomes one stderr line and exit 2; it keeps main's
    signature, so `main()` with argv defaulted still type-checks."""

    @functools.wraps(main)
    def wrapper(argv: list[str] | None = None) -> int:
        """Run main, turning a Fatal into one stderr line and exit 2."""
        try:
            return main(argv)
        except Fatal as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_FATAL

    return cast(M, wrapper)


def emit(payload: dict[str, Any], as_json: bool, lines: list[str]) -> None:
    """Print a result as JSON for a caller or as plain lines for a person."""
    print(json.dumps(payload, indent=1) if as_json else "\n".join(lines))


def load_config(name: str) -> dict[str, Any]:
    """One registry file from the plugin's config folder."""
    return tomllib.loads((PLUGIN_ROOT / "config" / name).read_text(encoding="utf-8"))


def shared_file(component: str, name: str) -> str:
    """A file of a shared component (`[skill] shared`): baked beside `scripts/` in a packed skill
    folder, or under the plugins root's `shared/` in the app's checkout."""
    baked = PLUGIN_ROOT / component / name
    checkout = PLUGIN_ROOT.parent.parent / "shared" / component / name
    for path in (baked, checkout):
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise Fatal(f"shared file {component}/{name} is neither baked at {baked} nor at {checkout}")


#: Each Task QA key's line in the shared METHOD.md and the heading or lead line of the section it must
#: sit in (None: anywhere), so the method is their one source.
METHOD_LINES = {
    # Review note (#3302): `The pass line is 10.0` is not read as 0.0, nor `-0.60` as 0.60, because a digit and
    # a point must come right after the literal text; neither matches, so the method is refused for no pass line.
    "pass_line": (None, re.compile(r"The pass line is (\d\.\d+)")),
    "tiers": ("### Three tiers of failure", re.compile(r"^- \*\*Tier ([1-9]\d*): ([^*]+)\*\* \(([^)]+)\)\.", re.M)),
    "ratings": (
        "### Grader Rating",
        re.compile(r"^\| (\w+) \(`(\w+)`\) \| (?:(\d\.\d+) or less|more than (\d\.\d+)) \|$", re.M),
    ),
    "false_pass": (
        "### Important rules",
        re.compile(r"you cannot rate its performance as ([^.\n]+)\."),
    ),
    "issues": ("### Issues that are not the agent's", re.compile(r"^- `(\w+)` \(([^;)]+); owner ([\w ]+)\): ", re.M)),
    "owners": ("The owners:", re.compile(r"^- `(\w+)`: ", re.M)),
    "realism": (
        "## Task realism",
        re.compile(r"^- `(\w+)` \(([^,)]+), a (point|flaw) the task should (?:meet|not show)\): ", re.M),
    ),
}
#: A line shaped like a tier (bold or not, any case, `Tier3` too), rating row (cell padding or none) or keyed item at
#: any indent, bullet or number marker and spacing, its key backticked, bare or hyphenated; unread is refused.
# Review note (STA-372): refusing such a line anywhere, examples and prose like `- Note: ...` included, is deliberate:
# that is a bare owner line's shape, which no pattern can tell from prose, and skipping it would let `ra_check` hold
# less than the brief shows. So is refusing a second pass-line sentence. A revision that adds one fails by name at
# plan time; a worked example belongs in a fence, which is never read.
KEY_LINE_SHAPE = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+(?:\*\*)?(?i:tier)(?![A-Za-z])|\|[^|\n]*\((?:`[^`]*`|[\w-]+)\)[ \t]*\|"
    r"|(?:[-*+]|\d{1,9}[.)])[ \t]+(?:`[^`]*`|[\w-]+[ \t]*[(:]))",
    re.M,
)
#: A Markdown code fence: up to three spaces in, then three or more tildes, or backticks with no backtick after them,
#: the run taken whole (`(?!`)`), so a long run is not rescanned for each shorter split of it.
FENCE = re.compile(r"^ {0,3}(`{3,}(?!`)(?!.*`)|~{3,})")
#: A line of an indented code block: four spaces or a tab in.
INDENTED = re.compile(r"^(?: {4}| {0,3}\t)")
#: A Setext underline: up to three spaces in, then only `=` or only `-`.
SETEXT = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
#: An ATX heading: up to three spaces in, one to six `#`s, then a space or the line's end.
ATX_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
#: A block quote's marker: up to three spaces in, `>`, then one optional space.
QUOTE = re.compile(r"^ {0,3}> ?")
#: A thematic break: up to three spaces in, then three or more of one of `-`, `*` or `_`, spaces between allowed.
THEMATIC_BREAK = re.compile(r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
#: The padding cmark-gfm's table scanners allow around a cell: spaces, tabs, vertical tabs and form feeds.
TABLE_PAD = " \t\v\f"
#: A table's delimiter row: up to three spaces in, padded cells of hyphens with an optional colon at either end, and a
#: pipe or a colon (hyphens alone underline a Setext heading); the end pad is read once, so a long one is not rescanned.
TABLE_DELIMITER = re.compile(
    rf"^ {{0,3}}(?! )(?=.*[|:])\|?[{TABLE_PAD}]*:?-+:?[{TABLE_PAD}]*(?:\|[{TABLE_PAD}]*:?-+:?[{TABLE_PAD}]*)*"
    rf"(?:\|[{TABLE_PAD}]*)?$"
)
#: A list item: its marker (a bullet, or one to nine ASCII digits and `.` or `)`) and the spaces before its text.
LIST_ITEM = re.compile(r"^( {0,3}(?:[-*+]|[0-9]{1,9}[.)]))( +|$)")
#: A word in any quote marks prose uses for a name: straight or curly, double or single, or backticks.
QUOTED = re.compile(r"[\"“”'‘’`](\w+)[\"“”'‘’`]")


def closes(fence: str, line: str) -> bool:
    """Whether *line* closes the code block *fence* opened: a bare fence of its character at least as long, so a
    `~~~` line inside a backtick block is code."""
    mark = FENCE.match(line)
    # Review note (STA-372): `refuse_setext`, the only caller, passes *line* with its tabs expanded to spaces, so a
    # closer with a tab after it (`~~~\t`) closes here, as it does in cmark-gfm.
    return bool(mark and mark.group(1).startswith(fence) and not line.strip(" ").strip(fence[0]))


def cells(row: str) -> int:
    """How many cells a table row holds: each pipe splits it except one right after a backslash (cmark-gfm's only cell
    escape), a pipe in a code span splits too, and a pipe at the start, or before only `TABLE_PAD`, opens no cell."""
    # Review note (STA-372): backslash parity does not count. cmark-gfm 2025.10.22 reads `a\\|b|c` (two backslashes)
    # as two cells, `a|b` and `c`, and `\\|a` as one, since its cell scanner takes `\|` as an escape wherever it
    # stands; the backslashes pair up only later, in inline parsing.
    # Review note (STA-372): only spaces and tabs are stripped at the start, since cmark-gfm skips only those before
    # a row, so a leading `\f` or `\v` is cell text: `\f| a |` is two cells, and over `|---|` it renders `<h2>`.
    parts = re.sub(r"\\\|", "x", row.lstrip(" \t").rstrip(TABLE_PAD)).split("|")
    return len(parts) - (len(parts) > 1 and not parts[0]) - (len(parts) > 1 and not parts[-1])


#: Blocks that end any paragraph or table above the line that opens them: a rule, an ATX heading, a fence and a quote.
OPENERS = (THEMATIC_BREAK, ATX_HEADING, FENCE, QUOTE)


def interrupts(text: str) -> bool:
    """Whether *text* opens a block that can end a paragraph in its own item or quote: an opener, or a list item with
    text whose marker is a bullet or the number 1."""
    if any(block.match(text) for block in OPENERS):
        return True
    if not (item := LIST_ITEM.match(text)) or not text[item.end() :].strip(" "):
        return False
    marker = item.group(1).strip()
    return marker in ("-", "*", "+") or int(marker[:-1]) == 1


def refuse_setext(lines: list[str]) -> list[bool]:
    """Refuse a Setext heading (paragraph text over `=` or `-` in one list item or quote), which ATX section bounds
    miss, and return whether each line is a fence or code in one, found inside the items and quotes that hold them."""
    # Review note (STA-372): one walk both refuses and returns the fence mask, since its two callers, `diagnosis()`
    # and `ra_plan.demoted`, need both. A caller taking the mask without the refusal would bound sections by ATX
    # headings alone and miss a Setext heading.
    # Review note (STA-372): a `---` inside a raw HTML block (`<div>` ... `</div>`) is refused too, though Markdown
    # keeps it as HTML. That refusal names the line and the fix. METHOD.md has no HTML, and honouring HTML blocks
    # would mean adding CommonMark's seven HTML start and end rules to a guard whose only job is refusing headings.
    boxes: list[int | None] = []  # the open list items (each its content's indent) and quotes (None), outermost first
    fence = ""  # the code fence open in the innermost item or quote
    para = table = False  # the line above, in the innermost open box: paragraph text, a table row
    header = 0  # the cells of the line above when it is paragraph text: a table's header if a delimiter row matches
    spent = False  # a delimiter row under this paragraph's text headed no table, so GFM starts none later in it
    fresh = False  # the line above opened an empty list item, which a blank line closes
    fenced: list[bool] = []  # whether each line read so far is a fence or code inside one
    for at, line in enumerate(lines):
        rest, held, opened_empty, fresh = line.expandtabs(4), 0, fresh, False
        for width in boxes:
            if width is None and (mark := QUOTE.match(rest)):
                rest = rest[mark.end() :]
            elif width is None or rest[:width].strip(" "):
                break
            else:
                rest = rest[width:]
            held += 1
        if opened_empty and held == len(boxes) and not rest.strip(" "):
            held -= 1  # a blank line right under an empty marker line ends the item
        fenced.append(bool(fence) and held == len(boxes))
        if fenced[-1]:
            fence = "" if closes(fence, rest) else fence
            continue
        if held < len(boxes):
            # Review note (STA-372): any list marker here, empty or `2.` to `9.`, starts a new list, since the paragraph
            # is in the box this line left: commonmark.py 0.9.1 reads `> a`, `2. b` as a quote, then a list from 2. A
            # `===` here is lazy text, never an underline, since an underline cannot be a lazy line. `- item`, `===`,
            # `---` renders one item holding `item` and `===`, then a rule, so `SETEXT` stays out of this check.
            if para and rest.strip(" ") and not any(block.match(rest) for block in (*OPENERS, LIST_ITEM)):
                # cmark-gfm keeps a lazy line's leading spaces as cell text, so a pipe after them opens a cell: `> a`,
                # ` | b |`, `> |---|---|` is a table.
                # Review note (STA-372): a lazy line never spends the paragraph, since cmark-gfm tries a table only on a
                # line inside the paragraph's container: `> x`, `|---|---|`, `> y`, `> |---|` is a table headed `y`.
                table, header = False, cells(rest) + (rest[:1] == " " and rest.lstrip(" ")[:1] == "|")
                continue  # a lazy line: paragraph text that stays in the item or quote above, never an underline
            # Review note (STA-372): a blank line reaches here only when it lacks an open quote's `>` or follows an item
            # opened empty, since its empty columns match every item's width above. So `- outer`, `  - inner`, a blank
            # line, `    Title`, `    ---` keeps both items, so its heading is refused, as commonmark.py renders `<h2>`.
            del boxes[held:]
            fence, para, table, header = "", False, False, 0  # a fence closes with the item or quote that holds it
        elif para and SETEXT.match(rest):
            raise Fatal(
                f"METHOD.md line {at + 1} underlines {lines[at - 1].strip()!r} as a Setext heading; write it as an "
                "ATX `#` heading, or put a blank line above a `---` rule"
            )
        while True:
            item = LIST_ITEM.match(rest)
            if mark := QUOTE.match(rest):
                boxes.append(None)
                rest, fresh = rest[mark.end() :], False
            elif item and not THEMATIC_BREAK.match(rest) and (not para or interrupts(rest)):
                marker, gap = item.groups()
                fresh = not rest[item.end() :].strip(" ")
                width = len(marker) + (len(gap) if len(gap) <= 4 and not fresh else 1)
                boxes.append(width)  # an empty item, or one opening with indented code, holds its marker + 1 columns
                rest = rest[width:]
            else:
                break
            # Review note (STA-372): `spent` needs no reset here: `para` turns False, so this line's own `spent` update
            # clears it. cmark-gfm renders `x`, `|---|---|`, `- a`, `  |---|`, `Title`, `---` as a list holding a
            # one-cell table, then `<h2>Title</h2>`, which the walk refuses too; `  Title` would be a row of that table.
            para, table, header = False, False, 0
        if mark := FENCE.match(rest):
            # Review note (STA-372): `spent` needs no reset here, since the first line after the fence reads `para` as
            # False and clears it, and a delimiter on that line starts no table, as the fence set `header` to 0.
            fence, para, table, header = mark.group(1), False, False, 0
            fenced[-1] = True
            continue
        # Review note (STA-372): tabs are spaces by now (`expandtabs` above), so this is CommonMark's blank line; a
        # nonbreaking space is text.
        blank = not rest.strip(" ")
        code = not (blank or para) and bool(INDENTED.match(rest))
        opens = any(block.match(rest) for block in OPENERS)
        # Review note (STA-372): a line without pipes under a table is still a row in GFM (spec example 202), and
        # cmark-gfm renders `| a | b |`, `|---|---|`, `Title`, `---` as a table whose last row is `Title`, then a rule.
        # So only a blank line, a line with no cell (`|`), indented code or another block ends `table`.
        delimiter = bool(TABLE_DELIMITER.match(rest))
        table = not (blank or opens or code) and (
            table and cells(rest) > 0 or delimiter and not spent and cells(rest) == header
        )
        spent = para and (spent or delimiter)  # `para` is not yet updated, so it says this line is under paragraph text
        para = not (blank or code or table or ATX_HEADING.match(rest) or THEMATIC_BREAK.match(rest))
        spent = spent and para
        header = cells(rest) if para else 0
    return fenced


def method_section(text: str, heading: str | None) -> tuple[int, str]:
    """The offset and text of the section *heading* (closing `#`s allowed) opens in *text*, up to the next heading
    of its level or above, or any heading for a plain line. None gives all of *text*; a repeat is refused."""
    if heading is None:
        return 0, text
    closing = r"(?:[ \t]+#+)?" if heading.startswith("#") else ""
    matches = list(re.finditer(rf"^ {{0,3}}{re.escape(heading)}{closing}[ \t]*$", text, re.M))
    if len(matches) > 1:
        raise Fatal(f"METHOD.md repeats {heading!r}, so ra_check would read only the first of its sections")
    if not matches:
        return 0, ""
    found = matches[0]
    level = len(heading) - len(heading.lstrip("#")) or 6
    end = re.compile(rf"^ {{0,3}}#{{1,{level}}}(?:[ \t]|$)", re.M).search(text, found.end())
    return found.start(), text[found.start() : end.start() if end else len(text)]


def method_rows(text: str) -> dict[str, list[Any]]:
    """Each METHOD_LINES kind's rows in *text* (fenced lines blanked); refused when a kind has none or a line
    shaped like a key is one no pattern read."""
    found: dict[str, list[Any]] = {}
    read: set[int] = set()
    for kind, (heading, pattern) in METHOD_LINES.items():
        offset, section = method_section(text, heading)
        matches = list(pattern.finditer(section))
        found[kind] = [match.groups() if len(match.groups()) > 1 else match.group(1) for match in matches]
        read |= {offset + match.start() for match in matches}
    if missing := [kind for kind, rows in found.items() if not rows]:
        raise Fatal(f"METHOD.md states no {', '.join(missing)} line in the form the run-analysis checks read")
    shaped = (line.start() for line in KEY_LINE_SHAPE.finditer(text))
    if unread := [text[start:].split("\n", 1)[0] for start in shaped if start not in read]:
        raise Fatal(f"METHOD.md has key lines the run-analysis checks cannot read: {unread}")
    return found


def check_method_names(found: dict[str, list[Any]]) -> None:
    """Refuse a repeated key, rating label, owner or pass line in *found*, an issue owner that
    `The owners:` lacks, and a tier list without Tier 1."""
    keys = {kind: [row[0] for row in found[kind]] for kind in ("tiers", "issues", "realism")}
    keys |= {"ratings": [row[1] for row in found["ratings"]], "rating labels": [row[0] for row in found["ratings"]]}
    for kind, names in (keys | {"owners": found["owners"]}).items():
        if repeated := sorted({name for name in names if names.count(name) > 1}):
            raise Fatal(f"METHOD.md repeats {kind} {repeated}; ra_check would hold only the last")
    named = {owner for *_, owners in found["issues"] for owner in owners.split(" or ")}
    if stray := sorted(named - set(found["owners"])):
        raise Fatal(f"METHOD.md's issues name owners {stray} that `The owners:` lacks, so no report could file them")
    if len(found["pass_line"]) > 1:
        raise Fatal(f"METHOD.md repeats pass_line {found['pass_line']}; ra_check would hold only the first")
    # Review note (STA-372): `int()` never sees `01`. The tiers pattern reads only `[1-9]\d*`, so a `Tier 01` line
    # stays unread and `KEY_LINE_SHAPE` refuses it by name (`test_a_zero_padded_tier_number_is_refused`).
    if 1 not in {int(number) for number, *_ in found["tiers"]}:
        raise Fatal("METHOD.md states no Tier 1, though every task must fail on a Tier 1 call")


def method_ratings(found: dict[str, list[Any]]) -> dict[str, dict[str, Any]]:
    """The rating table by key, its gap bands checked to rise and join, each rating rule 2 quotes marked
    `refused_on_false_pass`."""
    ratings = {
        key: {"label": label, "max_gap": float(gap) if gap else math.inf} for label, key, gap, _ in found["ratings"]
    }
    cutoffs = [row["max_gap"] for row in ratings.values()]
    if any(low >= high for low, high in zip(cutoffs, cutoffs[1:], strict=False)):
        raise Fatal(f"METHOD.md's rating cutoffs {cutoffs} do not rise, so a later rating never applies")
    for at, (*_, floor) in enumerate(found["ratings"]):
        if floor and (not at or float(floor) != cutoffs[at - 1]):
            raise Fatal(f"METHOD.md's rating 'more than {floor}' does not start where the rating above it ends")
    clauses = {clause: QUOTED.findall(clause) for clause in found["false_pass"]}
    if bare := [clause for clause, labels in clauses.items() if not labels]:
        raise Fatal(f"METHOD.md's rule 2 clauses {bare} quote no rating to mark `refused_on_false_pass`")
    refused = [label for labels in clauses.values() for label in labels]
    if unknown := sorted(set(refused) - {row["label"] for row in ratings.values()}):
        raise Fatal(f"METHOD.md's rule 2 names {unknown}, which its rating table lacks")
    for row in ratings.values():
        if row["label"] in refused:
            row["refused_on_false_pass"] = True
    if not any(row.get("refused_on_false_pass") for row in ratings.values()):
        raise Fatal(f"METHOD.md's rule 2 names {refused}, no rating of its table (`refused_on_false_pass`)")
    if list(ratings.values())[-1]["max_gap"] != math.inf:
        raise Fatal("METHOD.md's last rating must take any gap (`max_gap` of 'more than'), or a wide gap has none")
    return ratings


def check_score_scale(text: str, found: dict[str, list[Any]]) -> None:
    """Refuse a pass line with any nonzero digit past the brief's two decimals or above 1 (ra_check holds `own_score`
    to 0-1), and a rule in *text* restating the pass line as another number, even across a soft line break."""
    line, stated = float(found["pass_line"][0]), Decimal(found["pass_line"][0])
    if stated != stated.quantize(Decimal("0.01")):
        raise Fatal(
            f"METHOD.md's pass line {found['pass_line'][0]} has more than two decimals, so the brief's "
            f"{line:.2f} and ra_check would differ"
        )
    if line > 1:
        raise Fatal(f"METHOD.md's pass line {found['pass_line'][0]} falls outside the 0-1 score scale")
    # Review note (STA-372): rating cutoffs are not held to 1. `grader_gap` takes the raw recorded reward, which has
    # no upper bound (test_check's uncovered-last-gap test), so a gap past 1 can occur and a band can end past 1.
    # Review note (STA-372): only the forms the method itself uses to restate its pass line are read. A wider scan
    # would refuse the shipped method, whose bad example says "above 0.70 ... at the pass line" (METHOD.md line 146),
    # or would have to parse English. So "0.70 or lower", or "threshold is 0.70", are prose the brief shows unchecked;
    # an unrelated "score above 0.70" is refused by value, so move that example into a fence.
    gap = r"(?:[ \t]*\n[ \t]*|[ \t]+)"  # spaces, or one soft line break but never a paragraph break
    restated = re.findall(rf"\b(?:at{gap}or{gap}below|score{gap}(?:is{gap})?above){gap}(-?\d+(?:\.\d+)?)", text)
    if stray := sorted({value for value in restated if float(value) != line}):
        raise Fatal(
            f"METHOD.md's rules restate the pass line as {stray}, not {found['pass_line'][0]}, "
            "so brief and check differ"
        )


def check_rule_bans(text: str, ratings: dict[str, dict[str, Any]]) -> None:
    """Refuse a rating the Important rules in *text* quote that no false-pass clause marks, so a ban worded
    another way cannot bind the brief while ra_check misses it."""
    names = [name for key, row in ratings.items() for name in {key.casefold(), row["label"].casefold()}]
    if shared := sorted({name for name in names if names.count(name) > 1}):
        raise Fatal(
            f"METHOD.md's ratings share the names {shared}, one's key and another's label, so a ban is ambiguous"
        )
    by_name = {name.casefold(): row for key, row in ratings.items() for name in (key, row["label"])}
    _, rules = method_section(text, METHOD_LINES["false_pass"][0])
    # Review note (STA-372): only a quoted name counts. Rule 3 of the shipped method names Good, Fair and Poor bare
    # to explain downgrades (METHOD.md line 160), so reading bare names would refuse it. A quoted name that only
    # explains is refused too, and the refusal names the rating and the clause form to use.
    quoted = {word for word in QUOTED.findall(rules) if word.casefold() in by_name}
    if unmarked := sorted(word for word in quoted if not by_name[word.casefold()].get("refused_on_false_pass")):
        raise Fatal(
            f"METHOD.md's Important rules quote ratings {unmarked} that no `you cannot rate its performance as` "
            "clause names, so ra_check would not refuse them; state each ban in that form"
        )


def diagnosis() -> dict[str, Any]:
    """The Task QA keys (issue #2341) read from the shared METHOD.md, which alone states them, for ra_check; refused,
    never read in part, when a check it runs finds a line the brief and ra_check would read differently."""
    lines = shared_file("failure-analysis", "METHOD.md").split("\n")
    fenced = refuse_setext(lines)
    # Review note (STA-372): indented code is still read. Blanking it, as fences are, would silently drop a key line
    # nested in a list, since four spaces after a blank line can be code or list content; read, it is refused by name.
    # A pass line written only in indented code is the same number in the brief and in ra_check, and a second one
    # is refused as a repeat.
    text = "\n".join("" if code else line for line, code in zip(lines, fenced, strict=True))
    found = method_rows(text)
    check_method_names(found)
    ratings = method_ratings(found)
    check_score_scale(text, found)
    check_rule_bans(text, ratings)
    return {
        "pass_line": float(found["pass_line"][0]),
        "owners": found["owners"],
        "tiers": {number: {"label": label, "note": note} for number, label, note in found["tiers"]},
        "ratings": ratings,
        "issues": {key: {"label": label, "owners": owners.split(" or ")} for key, label, owners in found["issues"]},
        "realism": {key: {"label": label, "want": kind == "point"} for key, label, kind in found["realism"]},
    }


def grader_gap(own_score: float, reward: float) -> float:
    """How far the grader's score sits from the analyst's own, rounded so 0.65 against 0.60 is 0.05."""
    return round(abs(own_score - reward), 6)


def best_rating(ratings: dict[str, Any], gap: float) -> str:
    """The best grader rating a gap allows; the registry lists ratings best first."""
    return next(key for key, row in ratings.items() if gap <= row["max_gap"])


def write_text(path: Path, text: str) -> None:
    """Write a file whole or not at all; each writer has its own temporary file, so group steps
    running at once never replace one another's half-written copy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    part = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        part.chmod(0o644)
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def write_json(path: Path, value: Any) -> None:
    """Write a JSON file whole or not at all."""
    write_text(path, json.dumps(value, indent=1) + "\n")


def load_index(out: Path) -> dict[str, Any]:
    """The index ra_fetch wrote into an output folder."""
    path = out / INDEX_NAME
    if not path.is_file():
        raise Fatal(f"no {INDEX_NAME} in {out}: run ra_fetch.py first")
    return json.loads(path.read_text(encoding="utf-8"))


def slug(text: str) -> str:
    """A folder-safe form of a name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.") or "unnamed"


def one_line(text: Any) -> str:
    """Platform text made safe to quote in a brief: one line, no backticks or heading marks."""
    return " ".join(re.sub(r"[`#]", "", str(text)).split())


def problem_key(task_id: str, task: dict[str, Any]) -> str:
    """The problem a task poses: the digest of the files it gives the agent, or the task itself when
    none was read (a report before 0.10.0, or a tree the platform did not serve)."""
    return task.get("problem") or task_id


def display_name(name: Any) -> str:
    """A task name as a brief's table cell shows it, and as the master copies it back."""
    return one_line(name).replace("|", "/")


def pass_rule(bar: float | None) -> str:
    """What "passed" means in a report: any reward above 0, or at or above the bar the caller set."""
    return "reward above 0; no pass bar was set" if bar is None else f"reward {bar:g} or more"


def passed(outcome: str, reward: float | None, bar: float | None) -> bool:
    """Whether a scored reward passes: above 0 by default, at or above a bar the caller set."""
    if outcome != "scored" or reward is None:
        return False
    return reward > 0 if bar is None else reward >= bar


DRAFT_PREFIX = "draft-"


def draft(path: Path) -> Path:
    """Where an agent writes a file: Claude Code refuses subagent writes to names like summary.md."""
    return path.with_name(DRAFT_PREFIX + path.name)


def group_files(out: Path, capability: str) -> tuple[Path, Path]:
    """A capability group's analysis and summary files."""
    folder = out / "sections" / capability
    return folder / "analysis.md", folder / "summary.md"


def promote_drafts(out: Path, index: dict[str, Any]) -> None:
    """Move each agent-written draft over the final file it stands for."""
    finals = [out / path for unit in units(index).values() for path in unit_files(index, unit)]
    for capability in sorted({task["capability_key"] for task in index["tasks"].values()}):
        finals += group_files(out, capability)
    for final in [*finals, out / "SUMMARY.md"]:
        if draft(final).is_file():
            os.replace(draft(final), final)


def single_task(index: dict[str, Any]) -> bool:
    """A run of one job: its task analysis is the whole report, with no group or master summary."""
    return index["mode"] == "job" and len(index.get("job_ids") or [None]) <= 1


def page_name(index: dict[str, Any], unit: dict[str, Any]) -> str:
    """A page's task names joined, as the briefs and reports name it."""
    return ", ".join(index["tasks"][task_id]["name"] for task_id in unit["task_ids"])


def configuration_folder(execution: dict[str, Any]) -> str:
    """A configuration's folder: a readable prefix of its label and a digest of its raw values, so a
    long label fits the file-name limit and two configurations that read alike never share one."""
    effort = (execution.get("configuration") or {}).get("reasoning_effort")
    raw = json.dumps([execution["harness"], execution["model"], effort])
    return f"{slug(configuration(execution))[:48].rstrip('-.')}-{hashlib.sha256(raw.encode()).hexdigest()[:8]}"


def configuration(execution: dict[str, Any]) -> str:
    """The harness, model and reasoning setting an execution ran on, as one line."""
    effort = (execution.get("configuration") or {}).get("reasoning_effort")
    parts = (execution["harness"], execution["model"], *([effort] if effort else []))
    return one_line(" · ".join(str(part) for part in parts))


def page_tasks(tasks: dict[str, Any], executions: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    """Each task and configuration folder that ran, mapped to the task its page is named after: the
    first by name, then id, of its problem's tasks that ran on that configuration."""
    members: dict[tuple[str, str], list[str]] = {}
    for execution in executions:
        task_id = execution["task_id"]
        # Review (PR 1237), shown not to occur: a problem whose tasks sit in two capability groups
        # would leave one group without a page; none of 16 production task/-llm-judge twin pairs
        # (first 20,500 tasks, 2026-10-27) differs in primary capability.
        key = (problem_key(task_id, tasks[task_id]), configuration_folder(execution))
        members.setdefault(key, [])
        if task_id not in members[key]:
            members[key].append(task_id)
    found: dict[tuple[str, str], str] = {}
    for (_, folder), task_ids in members.items():
        first = min(task_ids, key=lambda t: (tasks[t]["name"], t))
        found.update({(task_id, folder): first for task_id in task_ids})
    return found


def units(index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each page that ran, by unit id: one problem's tasks on one configuration, named after its first task;
    executions in task order, then oldest first, with a page `attempt` and their task's `round` and status."""
    created = {g["group_id"]: g["created_at"] for g in index["run_groups"]}
    ordered = sorted(
        index["executions"],
        key=lambda e: (
            created.get(e["run_group_id"], ""),
            e["sample_ordinal"],
            e["attempt_number"],
            e["started_at"] or "",
        ),
    )
    pages = page_tasks(index["tasks"], ordered)
    found: dict[str, dict[str, Any]] = {}
    for execution in ordered:
        folder = configuration_folder(execution)
        page = pages[(execution["task_id"], folder)]
        unit = found.setdefault(
            f"{page}/{folder}",
            {"task_id": page, "configuration": configuration(execution), "slug": folder, "executions": []},
        )
        done = sum(e["task_id"] == execution["task_id"] for e in unit["executions"])
        unit["executions"].append({**execution, "round": done + 1})
    tasks = index["tasks"]
    for unit in found.values():
        unit["task_ids"] = sorted({e["task_id"] for e in unit["executions"]}, key=lambda t: (tasks[t]["name"], t))
        status = {}
        for task_id in unit["task_ids"]:
            wins = [e["round"] for e in unit["executions"] if e["task_id"] == task_id and e["passed"]]
            status[task_id] = (
                "never passed" if not wins else "passed in the first round" if wins[0] == 1 else "passed after a rerun"
            )
        order = sorted(unit["executions"], key=lambda e: (unit["task_ids"].index(e["task_id"]), e["round"]))
        unit["executions"] = [
            {**e, "attempt": number, "task_status": status[e["task_id"]]} for number, e in enumerate(order, start=1)
        ]
    return found


def rounds(index: dict[str, Any], built: dict[str, dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Each task's executions across its configurations, each with its `round` and `task_status`;
    pass *built* (from `units`) to reuse its executions instead of projecting them again."""
    by_task: dict[str, list[dict[str, Any]]] = {task_id: [] for task_id in index["tasks"]}
    for unit in (units(index) if built is None else built).values():
        for execution in unit["executions"]:
            by_task[execution["task_id"]].append(execution)
    return by_task


def unit_dir(index: dict[str, Any], unit: dict[str, Any]) -> str:
    """The folder holding one page's attempt files and summary: its first task's, on its configuration."""
    task = index["tasks"][unit["task_id"]]
    return f"sections/{task['capability_key']}/tasks/{task['slug']}/{unit['slug']}"


def summary_path(index: dict[str, Any], unit: dict[str, Any]) -> str:
    """Where a page's summary of its attempts lives under the output folder."""
    return f"{unit_dir(index, unit)}/summary.md"


def attempt_path(index: dict[str, Any], unit: dict[str, Any], execution: dict[str, Any]) -> str:
    """Where one attempt's own analysis lives under the output folder, numbered across its page."""
    return f"{unit_dir(index, unit)}/attempt-{execution['attempt']}.md"


def unit_files(index: dict[str, Any], unit: dict[str, Any]) -> list[str]:
    """A unit's analysis files: one per attempt, then its summary."""
    return [*(attempt_path(index, unit, e) for e in unit["executions"]), summary_path(index, unit)]


MARKER_RE = re.compile(r"<!-- built-from: ([0-9a-f]{16}) -->")


def fingerprint(*parts: str) -> str:
    """A short digest of the inputs a report is written from."""
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:16]


def marker(value: str) -> str:
    """The line a report carries to say which inputs it was built from."""
    return f"<!-- built-from: {value} -->"


def built_from(path: Path) -> str | None:
    """The fingerprint a report file carries, or None when the file or its marker is missing."""
    if not path.is_file():
        return None
    found = MARKER_RE.search(path.read_text(encoding="utf-8"))
    return found.group(1) if found else None


def suggestion_rules() -> str:
    """What a suggestion may never carry, stated once; the comparison brief includes it."""
    # Review note: the task, group and master briefs need not include it. The rule always let the
    # grader's breakdown explain what an attempt missed, as `source_says` and `grader.missed` do, and
    # barred it only from advice to the agent, which only the comparison brief still asks for.
    return (PLUGIN_ROOT / "scripts" / "templates" / "SUGGESTION-RULES.md").read_text(encoding="utf-8").strip()


def render(template: str, values: dict[str, str]) -> str:
    """Fill a brief template's {{name}} slots."""
    text = (PLUGIN_ROOT / "scripts" / "templates" / template).read_text(encoding="utf-8")
    for name, value in values.items():
        text = text.replace("{{" + name + "}}", value)
    return text
