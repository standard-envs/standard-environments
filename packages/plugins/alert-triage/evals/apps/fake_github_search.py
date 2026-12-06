"""GitHub's issue-search grammar as the eval world reads it, for `GET /search/issues` and the graph's `search`:
the qualifiers both apply, the ones they refuse, and the words a pull request must hold."""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from typing import Any

#: GitHub issue-search qualifiers the world does not apply: refused (a 422, or `UNHELD` in the graph) instead of
#: silently widening results.
UNSUPPORTED_QUALIFIERS = frozenset(
    {
        "archived",
        "assignee",
        "closed",
        "commenter",
        "comments",
        "created",
        "in",
        "interactions",
        "involves",
        "label",
        "language",
        "linked",
        "locked",
        "mentions",
        "merged",
        "milestone",
        "no",
        "org",
        "project",
        "reactions",
        "review",
        "reviewed-by",
        "status",
        "team",
        "team-review-requested",
        "updated",
        "user",
    }
)
#: The qualifiers the world applies, and the fields `sort:` orders by.
SUPPORTED_QUALIFIERS = frozenset({"repo", "is", "type", "state", "draft", "author", "head", "base", "review-requested"})
SORT_FIELDS = frozenset({"created", "updated", "comments"})


def _unquote(text: str) -> str:
    """Strip one pair of matching outer single or double quotes from `text`."""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _tokenize_query(query: str) -> list[tuple[str, bool]]:
    """Split a GitHub search query into `(token, quoted)` pairs so quoted colons and `#` terms stay free text."""
    lexer = shlex.shlex(query, posix=False)
    lexer.commenters = ""
    lexer.whitespace_split = True
    raw: list[str] = []
    try:
        for part in lexer:
            raw.append(part)
    except ValueError:  # GitHub reads what follows a quote that never closes as words and qualifiers
        raw += lexer.token[1:].split()  # `token` holds the quote and the rest of the query (shlex docs)
    # Review (bot, 2026-12-05), not changed: a quote inside a word, as in `author:"octo`, stays in the value. GitHub
    # keeps it too: its graph search found no pull request for `repo:cli/cli is:pr author:"williammartin` on
    # 2026-12-05, where `author:williammartin` found 279.
    tokens: list[tuple[str, bool]] = []
    for part in raw:
        unquoted = _unquote(part)
        tokens.append((unquoted, unquoted != part))
    return tokens


def _parse_sort(val: str) -> tuple[str, bool]:
    """Parse a `sort:<field>[-asc|-desc]` qualifier into `(field, reverse)` or raise ValueError."""
    low = val.lower()
    if low.endswith("-asc"):
        field, reverse = low[:-4], False
    elif low.endswith("-desc"):
        field, reverse = low[:-5], True
    else:
        field, reverse = low, True
    if field not in SORT_FIELDS:
        raise ValueError(f"unsupported search qualifier sort:{val}")
    return field, reverse


def updated_at(row: Mapping[str, Any]) -> float:
    """When a pull request last changed: its opening, close, edit or head push, or its latest comment, reply or
    review."""
    said = [c["at"] for c in row["comments"]] + [r["at"] for r in row["reviews"]]
    said += [c["at"] for thread in row["threads"] for c in thread["comments"]]
    moved = [row.get("closed_at") or 0, row.get("edited_at") or 0, row.get("pushed_at") or 0]
    return float(max([row["created"], *moved, *said]))


#: The graph's `IssueOrderField` values, as `sort_key` names them.
ORDER_FIELDS = {"CREATED_AT": "created", "UPDATED_AT": "updated", "COMMENTS": "comments"}


def sort_key(field: str, row: Mapping[str, Any]) -> float:
    """Numeric sort key for one pull request row under `sort:<field>`."""
    if field == "comments":
        return float(len(row["comments"]))
    return updated_at(row) if field == "updated" else float(row["created"])


def _match_qualifier(key: str, val: str, row: Mapping[str, Any]) -> bool:
    """Evaluate one supported non-`repo` GitHub PR search qualifier; unknown values raise ValueError."""
    low_val = val.lower()
    if (key, low_val) in {("is", "pr"), ("type", "pr")}:
        return True
    if (key, low_val) in {("is", "issue"), ("type", "issue")}:
        return False
    if (key, low_val) in {("is", "open"), ("state", "open")}:
        return row["state"] == "open"
    if (key, low_val) in {("is", "closed"), ("state", "closed")}:
        return row["state"] == "closed"
    if (key, low_val) == ("is", "merged"):
        return bool(row["merged"])
    if (key, low_val) == ("is", "unmerged"):
        return not row["merged"]
    if (key, low_val) in {("is", "draft"), ("draft", "true")}:
        return bool(row["draft"])
    if (key, low_val) == ("draft", "false"):
        return not row["draft"]
    if key == "author":
        return str(row["author"]).lower() == low_val
    if key in ("head", "base"):  # GitHub matches the start of the branch name, in any case
        return str(row[key]).lower().startswith(low_val)
    if key == "review-requested":  # nothing seeds a review request and no mutation the world runs makes one
        return False
    raise ValueError(f"unsupported search qualifier {key}:{val}")


ParsedQuery = tuple[set[str], set[str], list[tuple[str, str, bool]], list[str], tuple[str, bool] | None]


def parse_query(query: str, me: str | None) -> ParsedQuery:
    """Parse a search into `(repos, excluded_repos, qualifiers, terms, sort)`, refusing unsupported keys; a
    supported qualifier's value `@me` is the login `me`, and is refused when no user is signed in (`me` is None)."""
    repos: set[str] = set()
    excluded_repos: set[str] = set()
    qualifiers: list[tuple[str, str, bool]] = []
    terms: list[str] = []
    sort_spec: tuple[str, bool] | None = None
    for token, quoted in _tokenize_query(query):
        # GitHub reads these as logical operators, never as words (2026-12-04)
        if not quoted and token in ("AND", "OR", "NOT"):
            raise ValueError(f"unsupported search operator {token}")
        # `gh search` sends its words inside `( … )`, which GitHub reads as grouping
        if not quoted and token in ("(", ")"):
            continue
        if not quoted and ":" in token:
            negated = token.startswith("-")
            body = token[1:] if negated else token
            key, _, raw_val = body.partition(":")
            low_key, val = key.lower(), _unquote(raw_val)
            if val == "@me" and low_key in SUPPORTED_QUALIFIERS:  # `foo:@me` names no qualifier, so it stays a word
                if me is None:
                    raise ValueError(f"unsupported search qualifier {token}: no user is signed in")
                val = me
            if low_key == "sort":
                if negated:
                    raise ValueError(f"unsupported search qualifier {token}")
                sort_spec = _parse_sort(val)
                continue
            if low_key == "order" or low_key in UNSUPPORTED_QUALIFIERS:
                raise ValueError(f"unsupported search qualifier {low_key!r}")
            if low_key == "repo":
                (excluded_repos if negated else repos).add(val.lower())
                continue
            if low_key in SUPPORTED_QUALIFIERS:
                # Validate fixed-enum qualifier values up front even when no pull request is held.
                if low_key in {"is", "type", "state", "draft"}:
                    _match_qualifier(low_key, val, {"state": "open", "merged": False, "draft": False, "author": ""})
                qualifiers.append((low_key, val, negated))
                continue
        terms.append(token.lower())
    return repos, excluded_repos, qualifiers, terms, sort_spec


def matches(repo: str, row: Mapping[str, Any], parsed: ParsedQuery) -> bool:
    """Whether pull request `row` in `repo` matches a parsed search."""
    repos, excluded_repos, qualifiers, terms, _sort = parsed
    low_repo = repo.lower()
    if (repos and low_repo not in repos) or low_repo in excluded_repos:
        return False
    for key, val, negated in qualifiers:
        matched = _match_qualifier(key, val, row)
        if matched if negated else not matched:
            return False
    if not terms:
        return True
    comments = "\n".join(str(comment["body"]) for comment in row["comments"])
    haystack = f"{row['title']}\n{row['body']}\n{comments}".lower()
    return all(term in haystack for term in terms)
