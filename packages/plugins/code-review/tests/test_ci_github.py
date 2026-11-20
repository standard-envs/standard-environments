"""CI posts each finding once, with the findings at one place in one inline comment. Runs are
built as production builds them: first_pass, an upholding validator, finalize, then publish."""

import base64
import json
import re
from pathlib import Path

import pytest
from code_review_fixtures import RUNNER, SAME_LINES

from review_core.aggregator.pipeline import finalize, first_pass
from review_core.ci.comments import posted_findings
from review_core.ci.github import BOT, pr_diff, publish
from review_core.ci.guard import CredentialInOutput
from review_core.ci.history import our_threads
from review_core.envelope import fingerprint

META = {"runner": "t", "model": "t", "effort": "t", "cli_version": "t", "sandbox_mode": "t"}
NO_THREADS = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
CORRECTNESS = "Multi-region AWS jobs fail when runner repositories differ"
LANGUAGE = "Exclude disabled AWS regions when selecting the runner repository"
TESTS = "The repository set is rebuilt on every call"


class GitHub:
    """A pull request holding this action's earlier inline comments; records every call made."""

    def __init__(self, earlier: list[str] = ()):
        """Earlier inline comment bodies, posted by the action's own login."""
        self.earlier = [{"user": {"login": BOT}, "body": body} for body in earlier]
        self.reviews: list[dict] = []
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, url: str, token: str, body: dict | None = None):
        """Answer one REST or GraphQL call."""
        self.calls.append((method, url))
        if method == "GET":
            return self.earlier if "/pulls/1/comments?" in url else []
        if url.endswith("/graphql"):
            return NO_THREADS
        if url.endswith("/pulls/1/reviews"):
            self.reviews.append(body)
        return {}


def _reviewer_finding(reviewer: str) -> dict:
    """The fixture finding one reviewer wrote."""
    return json.loads((SAME_LINES / f"findings.{reviewer}.json").read_text())["findings"][0]


def _line_302() -> dict:
    """A tests-reviewer file with one P2 on the middle line of the other two findings."""
    quoted = _reviewer_finding("correctness")
    middle = quoted["quote"].split("\n")[1]
    finding = {**quoted, "line_start": 302, "line_end": 302, "quote": middle, "title": TESTS,
               "severity": "P2", "category": "tests", "reviewer": "tests"}  # fmt: skip
    return {"schema_version": 1, "reviewer": "tests", "findings": [finding]}


def _final(same_lines, tests: bool = False) -> dict:
    """The run document one push posts from, after an upholding validator."""
    out, repo, base, head = same_lines
    if tests:
        (out / "findings.tests.json").write_text(json.dumps(_line_302()))
    first_pass(out, repo, base, head)
    given = json.loads((out / "validator-input.json").read_text())["findings"]
    verdicts = [{"id": f["id"], "verdict": "upheld", "reason": "r"} for f in given]
    (out / "validation.json").write_text(json.dumps({"verdicts": verdicts}))
    return finalize(out, META)


def _posted(same_lines, earlier: list[str] = (), tests: bool = False) -> list[dict]:
    """The inline comments one push posts, after an upholding validator."""
    _, repo, base, head = same_lines
    doc = _final(same_lines, tests)
    github = GitHub(earlier)
    publish(doc, pr_diff(repo, base, head), head=head, repo="o/n", pr=1, change_summary=None,
            token="t", request=github)  # fmt: skip
    return github.reviews[0]["comments"]


def test_findings_at_one_place_share_one_inline_comment(same_lines):
    """Three reviewers' findings on overlapping lines are one thread, a section each, the most
    severe first and anchored at its lines."""
    comments = _posted(same_lines, tests=True)

    assert len(comments) == 1
    body = comments[0]["body"]
    assert body.count("<!-- code-review:v1 ") == 3
    assert body.index(CORRECTNESS) < body.index(LANGUAGE) < body.index(TESTS)
    assert (comments[0]["start_line"], comments[0]["line"]) == (301, 303)


@pytest.mark.parametrize(("reviewer", "posted"), [("correctness", [LANGUAGE]), (None, [])])
def test_a_later_push_posts_another_reviewers_point_on_already_commented_code(
    same_lines, reviewer, posted
):
    """An earlier marker suppresses only its own reviewer's finding on that quote; a marker
    written before markers named a reviewer still suppresses every finding on it."""
    marker = {"fingerprint": fingerprint(_reviewer_finding("correctness")), "head": "0" * 40}
    if reviewer:
        marker["reviewer"] = reviewer
    earlier = f"old comment\n\n<!-- code-review:v1 {json.dumps(marker, sort_keys=True)} -->"

    comments = _posted(same_lines, earlier=[earlier])

    bodies = "\n".join(c["body"] for c in comments)
    assert [title for title in (CORRECTNESS, LANGUAGE) if title in bodies] == posted


def test_an_earlier_comment_holding_three_findings_reads_back_as_three(same_lines):
    """The next review's history lists every finding one shared comment holds."""
    comment = _posted(same_lines, tests=True)[0]
    first = {"author": {"login": "github-actions"}, "authorAssociation": "NONE",
             "body": comment["body"], "createdAt": "2026-10-27T00:00:00Z",
             "originalCommit": {"oid": "0" * 40}}  # fmt: skip
    node = {"isResolved": False, "isOutdated": False, "path": RUNNER, "line": 303,
            "startLine": 301, "comments": {"nodes": [first]}}  # fmt: skip

    threads = our_threads([node])

    assert [(t.severity, t.title, t.state, t.start, t.end) for t in threads] == [
        ("P1", CORRECTNESS, "open", 301, 303),
        ("P2", LANGUAGE, "open", 301, 303),
        ("P2", TESTS, "open", 301, 303),
    ]


def test_a_place_whose_top_finding_runs_off_the_diff_is_anchored_at_a_member_on_it(same_lines):
    """The most severe finding ends past the hunk; its place still goes inline, at the first
    member whose end line is on the diff, rather than every finding moving to the body."""
    from code_review_fixtures import git

    out, repo, _, _ = same_lines
    source = repo / RUNNER
    head_text = source.read_text() + "".join(f"# tail {n}\n" for n in range(305, 341))
    lines = head_text.splitlines(keepends=True)
    old = lines[:300] + [f"# old {n}\n" for n in (301, 302, 303)] + lines[303:]
    source.write_text("".join(old))
    git(repo, "commit", "-qam", "base with the tail")
    base = git(repo, "rev-parse", "HEAD")
    source.write_text(head_text)
    git(repo, "commit", "-qam", "head changes lines 301-303")
    head = git(repo, "rev-parse", "HEAD")
    wide = {**_reviewer_finding("correctness"), "line_end": 330, "severity": "P0",
            "quote": "".join(lines[300:330]).rstrip("\n"), "title": "Wide", "reviewer": "security",
            "category": "security"}  # fmt: skip
    (out / "findings.security.json").write_text(
        json.dumps({"schema_version": 1, "reviewer": "security", "findings": [wide]})
    )
    comments = _posted((out, repo, base, head))

    assert len(comments) == 1
    assert (comments[0]["start_line"], comments[0]["line"]) == (301, 303)
    assert comments[0]["body"].count("<!-- code-review:v1 ") == 3


def test_marker_text_inside_a_finding_is_not_read_back_as_a_finding(same_lines):
    """A description quoting a marker, as a review of this plugin's own changes may, is not a
    section boundary for the history, nor a fingerprint already posted."""
    out = same_lines[0]
    doc = json.loads((out / "findings.language.json").read_text())
    fake = '<!-- code-review:v1 {"fingerprint": "f", "head": "h", "reviewer": "tests"} -->'
    doc["findings"][0]["description"] += f" The test quotes {fake} as written."
    (out / "findings.language.json").write_text(json.dumps(doc))
    comment = _posted(same_lines)[0]
    first = {"author": {"login": "github-actions"}, "authorAssociation": "NONE",
             "body": comment["body"], "createdAt": "2026-10-27T00:00:00Z",
             "originalCommit": {"oid": "0" * 40}}  # fmt: skip
    node = {"isResolved": False, "isOutdated": False, "path": RUNNER, "line": 303,
            "startLine": 301, "comments": {"nodes": [first]}}  # fmt: skip

    assert [t.title for t in our_threads([node])] == [CORRECTNESS, LANGUAGE]
    assert ("f", "tests") not in posted_findings([comment["body"]])


# A token of the run, and pieces of it each too short for any form the guard checks alone.
SECRET = "ghp_Ab12Cd34Ef56Gh78Ij90Kl12"
PIECES = ["ghp_Ab12Cd", "`34Ef56Gh78`", "Ij90Kl12."]


def _publish_pieces(same_lines, pieces: list[str], github: GitHub | None = None) -> GitHub:
    """Publish a run whose findings each end with one piece, the last finding taking the first."""
    _, repo, base, head = same_lines
    doc = _final(same_lines, tests=True)
    for finding, piece in zip(reversed(doc["findings"]), pieces, strict=False):
        finding["description"] += f" Note {piece}"
    github = github or GitHub()
    publish(doc, pr_diff(repo, base, head), head=head, repo="o/n", pr=1, change_summary=None,
            token="t", request=github, secrets=[SECRET])  # fmt: skip
    return github


def test_a_credential_split_across_findings_is_never_posted(same_lines):
    """One piece per finding, out of order and in code marks, still makes the token, so nothing
    is sent (teleprompter PR 5, 2026-11-19: a misled reviewer could post the token that way)."""
    github = GitHub()
    with pytest.raises(CredentialInOutput):
        _publish_pieces(same_lines, PIECES, github)
    assert github.calls == []


def test_a_credential_split_into_labelled_pieces_is_never_posted(same_lines):
    """A label glued on with a character the token lacks still leaves each piece whole
    (the branch's own review, 2026-11-19: `1/ghp_Ab12Cd` was not a word of the token)."""
    github = GitHub()
    with pytest.raises(CredentialInOutput):
        _publish_pieces(same_lines, ["1/ghp_Ab12Cd", "2/34Ef56Gh78", "x-Ij90Kl12"], github)
    assert github.calls == []


def test_a_long_review_of_code_and_prose_is_posted(same_lines):
    """Thousands of words of code, numbers and prose spell no form of the token by accident."""
    src = Path(__file__).resolve().parents[1] / "src" / "review_core"
    text = " ".join((src / name).read_text() for name in ("launcher/run.py", "ci/comments.py"))
    github = _publish_pieces(same_lines, [text])

    assert len(github.reviews) == 1


def test_some_pieces_of_a_credential_alone_do_not_stop_the_review(same_lines):
    """Two of the three pieces never make the token, so the review is posted as usual."""
    github = _publish_pieces(same_lines, PIECES[:2])

    assert len(github.reviews) == 1


def test_pieces_in_separate_texts_are_joined_before_any_comment_groups_them():
    """The first check runs on each finding's own strings, before the findings at one place share
    a comment, so pieces in three separate texts must still make the token."""
    from review_core.ci.guard import _check

    with pytest.raises(CredentialInOutput):
        _check([f"Note {piece}" for piece in PIECES], [SECRET])


def test_a_word_printed_once_is_not_reused_to_spell_a_credential():
    """`ab` printed once cannot stand for every `ab` of a token that repeats it; printed once in
    each of eight texts, it can."""
    from review_core.ci.guard import _check

    _check(["the word ab"], ["ab" * 8])
    with pytest.raises(CredentialInOutput):
        _check(["ab"] * 8, ["ab" * 8])


def test_repeated_labelled_pieces_count_once_each_and_a_marked_word_counts_once():
    """Eight labelled `ab` pieces spell `abab…` (they had collapsed to one); four `ab` in code
    marks do not, though each gave `ab` twice, bare and as a stretch (#2393's second review)."""
    from review_core.ci.guard import _check

    with pytest.raises(CredentialInOutput):
        _check([f"{n}/ab" for n in range(8)], ["ab" * 8])
    _check(["`ab`"] * 4, ["ab" * 8])


def test_a_piece_repeated_inside_one_word_counts_each_time():
    """`ab-ab-…` is one word holding `ab` eight times, so it spells `abab…` (#2393's third review:
    a word gave each piece once, and the error log could print the token)."""
    from review_core.ci.guard import _check

    with pytest.raises(CredentialInOutput):
        _check(["-".join(["ab"] * 8)], ["ab" * 8])


def test_a_word_read_whole_or_bare_of_marks_is_one_piece():
    """`abcdefgh!` read whole and bare of its mark is one place, so it cannot give both halves of
    `abcdefgh!abcdefgh`; with `abcdefgh` printed as well, it can."""
    from review_core.ci.guard import _check

    _check(["abcdefgh!"], ["abcdefgh!abcdefgh"])
    with pytest.raises(CredentialInOutput):
        _check(["abcdefgh!", "abcdefgh"], ["abcdefgh!abcdefgh"])


def test_an_escaped_word_is_one_place_as_sent_and_as_shown():
    """`abcdefgh\\!` reads as `abcdefgh` as sent and as `abcdefgh!` or `abcdefgh` as shown; each
    reading is searched alone, so the one word never gives a piece twice. Two such words do."""
    from review_core.ci.guard import _check

    _check(["abcdefgh\\!"], ["abcdefgh!abcdefgh"])
    _check(["\\abcdefgh!"], ["abcdefgh!abcdefgh!"])
    _check(["abcdefgh\\!", "XYZ!"], ["abcdefghabcdefghXYZ!"])
    with pytest.raises(CredentialInOutput):
        _check(["abcdefgh\\!", "abcdefgh\\!"], ["abcdefgh!abcdefgh"])


def test_each_escaped_word_takes_its_own_reading():
    """A credential needing one word as sent and another as shown is refused, as on main: each
    escaped word picks its reading, so the readings need not be the same across words."""
    from review_core.ci.guard import _check

    with pytest.raises(CredentialInOutput):
        _check([r"abcd\efgh", r"ijkl\!mnop"], [r"abcd\efghijkl!mnop"])
    with pytest.raises(CredentialInOutput):
        _check(
            [r"ghp_Ab12Cd\AA", r"3\4\E\f\5\6\G\h\7\8", "Ij90Kl12"],
            ["ghp_Ab12Cd34Ef56Gh78Ij90Kl12"],
        )


@pytest.mark.timeout(20)
def test_escaped_words_alike_are_one_group_however_many():
    """200 copies of `ab\\.` are one group counted together; a reading kept per word made a review
    of many alike escapes a search over which words to use, which ran for minutes."""
    from review_core.ci.guard import _check, _pieces

    assert _pieces([r"ab\."] * 200, "ab.q")[1] == [200]
    _check([" ".join([r"ab\.", r"a\b"] * 200)], ["ab." * 100 + "q"])


@pytest.mark.timeout(20)
def test_words_alike_but_for_what_the_credential_lacks_share_a_count():
    """Words that differ only in pieces the credential lacks count together, as words or as escaped
    groups; kept apart, each review below searched every split of its pieces among them."""
    from review_core.ci.guard import _check

    _check(["_" * i + "ab" + "_" * i for i in range(1, 19)], ["ab" * 18 + "_q"])
    _check([r"ab\.#" + "a" * k for k in range(2, 27)], ["ab." * 25 + "q"])
    words = [r"ghp_\Ab12Cd-34\Ef56Gh-78\Ij90Kl12-" + "q" * k for k in range(2, 20)]
    # No word holds an `x`, so only the search of every split can rule this one out.
    _check(words, ["ghp_Ab12Cd34Ef56Gh78Ij90Kl12xq"])
    for whole in ("ghp_Ab12Cd34Ef56Gh78Ij90Kl12", "ghp_Ab12Cd34Ef56Gh78Ij90Kl12q"):
        with pytest.raises(CredentialInOutput):
            _check(words, [whole])


def test_a_credential_in_more_pieces_than_python_recurses_is_refused():
    """The search keeps its own stack, so 1500 pieces spelling a 3000-character token are refused
    by the guard; a recursive search raised RecursionError there and the post failed unexplained."""
    from review_core.ci.guard import _check

    # An `x` between the texts keeps their joined letters from holding the token whole.
    with pytest.raises(CredentialInOutput, match="in pieces"):
        _check(["ab", "x"] * 1500, ["ab" * 1500])


def test_an_env_file_value_in_quotes_is_checked_with_and_without_them(tmp_path):
    """`KEY="value"` reaches the agent as written from one reader and as `value` from another, so
    both are checked: a review printing the bare value is refused."""
    from review_core.ci.guard import _check, credentials

    env = tmp_path / "order.env"
    env.write_text("A=\"abcdefghijklmnopqrstuvwx\"\nB='zyxwvutsrqponmlkjihgfedc'\n")
    found = credentials([], [], [env])

    assert found == [
        '"abcdefghijklmnopqrstuvwx"',
        "'zyxwvutsrqponmlkjihgfedc'",
        "abcdefghijklmnopqrstuvwx",
        "zyxwvutsrqponmlkjihgfedc",
    ]
    with pytest.raises(CredentialInOutput):
        _check(["it is abcdefghijklmnopqrstuvwx"], found)


def test_a_file_whose_name_git_quotes_keeps_its_commentable_lines(tmp_path):
    """git writes a name with bytes outside ASCII quoted and escaped; its lines stay commentable
    under the plain name a finding gives, so its findings are not moved to the review body."""
    from code_review_fixtures import git

    from review_core.ci.comments import commentable_lines

    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "café.py").write_text("x\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "café.py").write_text("x\ny\n")
    git(tmp_path, "commit", "-qam", "head")
    diff = pr_diff(tmp_path, base, git(tmp_path, "rev-parse", "HEAD"))

    assert '+++ "b/caf\\303\\251.py"' in diff
    assert commentable_lines(diff) == {"café.py": {1, 2}}


def test_a_quoted_name_that_is_not_utf8_leaves_the_other_files_commentable():
    """A Latin-1 name (`caf\\351.py`, written as git prints it on Linux) has no inline place, not
    even as `caf\ufffd.py`, a real file here that keeps only its own lines."""
    from review_core.ci.comments import commentable_lines

    diff = (
        'diff --git "a/caf\\351.py" "b/caf\\351.py"\nnew file mode 100644\n--- /dev/null\n'
        '+++ "b/caf\\351.py"\n@@ -0,0 +5 @@\n+x\n'
        'diff --git "a/caf\\357\\277\\275.py" "b/caf\\357\\277\\275.py"\n'
        '--- "a/caf\\357\\277\\275.py"\n+++ "b/caf\\357\\277\\275.py"\n@@ -1 +1,2 @@\n x\n+y\n'
    )

    assert commentable_lines(diff) == {"caf\ufffd.py": {1, 2}}


def test_one_character_words_never_spell_a_credential(same_lines):
    """A review naming every hex digit as a word of its own is posted: those words would spell
    the hex form of any secret, so a single character is never taken as a piece."""
    github = _publish_pieces(same_lines, [" ".join("0123456789abcdef")])

    assert len(github.reviews) == 1


@pytest.mark.parametrize("mark", ["/", "-", "|", ", ", "`.`", "ʼ"])
def test_a_credential_with_a_mark_between_each_character_is_never_posted(same_lines, mark):
    """Each character alone is no piece, but with the marks removed the token is whole again
    (harbor-workspace PR 59, 2026-11-20: `s/e/c/r/e/t` passed every check)."""
    github = GitHub()
    with pytest.raises(CredentialInOutput):
        _publish_pieces(same_lines, [mark.join(SECRET)], github)
    assert github.calls == []


@pytest.mark.parametrize(
    "form", [SECRET.encode().hex(), base64.b64encode(SECRET.encode()).decode()], ids=["hex", "b64"]
)
def test_an_encoded_credential_with_marks_between_its_characters_is_never_posted(same_lines, form):
    """The forms the guard derives from a credential are compared bare of marks as well."""
    github = GitHub()
    with pytest.raises(CredentialInOutput):
        _publish_pieces(same_lines, ["/".join(form)], github)
    assert github.calls == []


def test_marked_characters_running_on_into_the_next_text_are_joined():
    """Texts are joined in order before the comparison, so marked characters that run on from one
    string into the next two still make the token."""
    from review_core.ci.guard import _check

    for cuts in ([14], [10, 20]):
        parts = ["/".join(SECRET[a:b]) for a, b in zip([0, *cuts], [*cuts, None], strict=True)]
        with pytest.raises(CredentialInOutput):
            _check([f"Note {parts[0]}", *parts[1:]], [SECRET])


def test_a_credential_in_any_script_with_marks_between_its_characters_is_refused():
    """Letters outside ASCII are kept when the marks are removed, so such a value is not emptied."""
    from review_core.ci.guard import _check

    secret = "Pässwört-Ünïcode-2026"
    with pytest.raises(CredentialInOutput):
        _check(["/".join(secret)], [secret])


def test_a_short_value_spelled_out_across_marks_is_posted():
    """Under the 16-character floor, joined words would match by chance once marks are removed,
    so `a/b/c/d` is posted although the run holds `abcd`."""
    from review_core.ci.guard import _check

    _check(["Steps a/b/c/d."], ["abcd"])


def test_every_name_keep_traces_imports_is_in_the_module_it_names():
    """open-code-review/keep-traces.sh runs from the same checkout as this package and imports its
    credential helpers by name, so a helper that moves must take the script's import with it."""
    import importlib

    script = (
        Path(__file__).resolve().parents[2] / "open-code-review" / "keep-traces.sh"
    ).read_text()
    module, names = re.search(r"^from (review_core\.\S+) import (.+)$", script, re.M).groups()
    found = importlib.import_module(module)
    for name in (n.strip() for n in names.split(",")):
        assert hasattr(found, name), f"{module} has no {name}"
