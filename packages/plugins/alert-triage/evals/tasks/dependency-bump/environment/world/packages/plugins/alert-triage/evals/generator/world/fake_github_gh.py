"""What `gh` asks of `api.github.com` (`../../world/github-git-and-cli.md`): any GraphQL document run against GitHub's
own schema (`github.graphql`), with the review rounds of `../../world/github-review-rounds.md`, and REST's pull body."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from exchange import Answer, stamp
from fake_github_rounds import Post, Refused, Reviewer, Rounds, association, cursor, page, reactions, rest_account
from fake_github_search import ORDER_FIELDS, matches, parse_query, sort_key, updated_at
from graphql import (
    BooleanValueNode,
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLError,
    GraphQLIncludeDirective,
    GraphQLResolveInfo,
    GraphQLSchema,
    GraphQLSkipDirective,
    GraphQLSyntaxError,
    InlineFragmentNode,
    Node,
    OperationDefinitionNode,
    SelectionNode,
    SelectionSetNode,
    Visitor,
    build_schema,
    execute_sync,
    get_directive_values,
    get_named_type,
    is_list_type,
    is_non_null_type,
    parse,
    print_ast,
    type_from_ast,
    validate,
    visit,
)
from graphql.execution.values import VariableValues, get_variable_values

#: What the plugin's sign-in asks for and no more (`intake/github_sign_in.py` refuses a `workflow` grant).
# Review (bot, 2026-11-14), not changed: not read from the plugin. A fake imports none of the code it
# is there to test, and its sidecar holds none; the gh test fails when this and the plugin's `SCOPE` differ.
SCOPES = "repo"
#: GitHub's public schema, written by `../fetch_github_schema.py`; every document is validated and run against it.
SCHEMA = Path(__file__).resolve().parent / "github.graphql"
#: The merge state each merge test gives, and what `mergeable` reads for it.
MERGEABLE = {"CLEAN": "MERGEABLE", "DIRTY": "CONFLICTING", "UNKNOWN": "UNKNOWN"}
#: Each REST repository link under the repository's API URL, as `tests/data/github/pull-1439.json` lists them.
REPOSITORY_LINKS = (
    ("archive_url", "/{archive_format}{/ref}"),
    ("assignees_url", "/assignees{/user}"),
    ("blobs_url", "/git/blobs{/sha}"),
    ("branches_url", "/branches{/branch}"),
    ("collaborators_url", "/collaborators{/collaborator}"),
    ("comments_url", "/comments{/number}"),
    ("commits_url", "/commits{/sha}"),
    ("compare_url", "/compare/{base}...{head}"),
    ("contents_url", "/contents/{+path}"),
    ("contributors_url", "/contributors"),
    ("deployments_url", "/deployments"),
    ("downloads_url", "/downloads"),
    ("events_url", "/events"),
    ("forks_url", "/forks"),
    ("git_commits_url", "/git/commits{/sha}"),
    ("git_refs_url", "/git/refs{/sha}"),
    ("git_tags_url", "/git/tags{/sha}"),
    ("issue_comment_url", "/issues/comments{/number}"),
    ("issue_events_url", "/issues/events{/number}"),
    ("issues_url", "/issues{/number}"),
    ("keys_url", "/keys{/key_id}"),
    ("labels_url", "/labels{/name}"),
    ("languages_url", "/languages"),
    ("merges_url", "/merges"),
    ("milestones_url", "/milestones{/number}"),
    ("notifications_url", "/notifications{?since,all,participating}"),
    ("pulls_url", "/pulls{/number}"),
    ("releases_url", "/releases{/id}"),
    ("stargazers_url", "/stargazers"),
    ("statuses_url", "/statuses/{sha}"),
    ("subscribers_url", "/subscribers"),
    ("subscription_url", "/subscription"),
    ("tags_url", "/tags"),
    ("teams_url", "/teams"),
    ("trees_url", "/git/trees{/sha}"),
    ("hooks_url", "/hooks"),
)


@functools.cache
def schema() -> GraphQLSchema:
    """GitHub's schema, built once per process: no request changes it. GitHub's own SDL breaks one of graphql-core's
    consistency rules (a deprecated field on an interface it implements), so that check is skipped."""
    return build_schema(SCHEMA.read_text(), assume_valid=True, assume_valid_sdl=True)


class Git(Protocol):
    """What this fake reads from the git server: branch tips, the default branch, the commits and files between two,
    and whether one merges into the other."""

    def refs(self, repo: str) -> dict[str, str]:
        """Every ref of `repo` with its commit."""
        ...

    def holds(self, repo: str) -> bool:
        """Whether a copy of `repo` is served."""
        ...

    def default_branch(self, repo: str) -> str:
        """The branch `repo` opens on."""
        ...

    def commits(self, repo: str, base: str, head: str) -> list[dict[str, str]]:
        """The commits commit `head` has that commit `base` does not, oldest first."""
        ...

    def changes(self, repo: str, base: str, head: str) -> list[dict[str, Any]] | None:
        """Each file commit `head` changes since it left commit `base`, with its lines added and removed; None when
        the two share no history."""
        ...

    def merges(self, repo: str, base: str, head: str) -> bool | None:
        """Whether commit `head` merges into commit `base` with no conflict; None when git cannot tell."""
        ...


class Unserved:
    """The git server of a world that serves no repository, so no branch was ever pushed."""

    def refs(self, repo: str) -> dict[str, str]:
        """No refs, since nothing is served."""
        return {}

    def holds(self, repo: str) -> bool:
        """No copy of any repository."""
        return False

    def default_branch(self, repo: str) -> str:
        """Never asked: `Gh.default_branch` asks only a server that holds the repository."""
        raise LookupError(f"no git server holds {repo}")

    def commits(self, repo: str, base: str, head: str) -> list[dict[str, str]]:
        """No commits, since no branch was pushed."""
        return []

    def changes(self, repo: str, base: str, head: str) -> list[dict[str, Any]]:
        """No changed files, since no branch was pushed."""
        return []

    def merges(self, repo: str, base: str, head: str) -> bool | None:
        """No merge test, since no branch was pushed."""
        return None


# Review (bot, 2026-11-14), not changed: the row stays a plain dict, like every table the fakes keep
# (Slack's messages, the minted tokens). A `TypedDict` here would type one table of four, and a
# misspelled key already fails the tests that hold each answer to its recording.
def new_pull(
    *, head: str, base: str, title: str, body: str, author: str, created: float, draft: bool = False
) -> dict[str, Any]:
    """One row of the pull request table, open and unmerged, with no comments, threads or reviews."""
    return {
        "state": "open",
        "merged": False,
        "head": head,
        "base": base,
        "title": title,
        "body": body,
        "author": author,
        "created": created,
        "draft": draft,
        "comments": [],
        "threads": [],
        "reviews": [],
    }


def _kept(selection: SelectionNode, variables: VariableValues) -> bool:
    """Whether `@skip` and `@include` leave a selection in the answer, as execution decides with `variables`; a
    directive it cannot read, its variable unsent or null, keeps it, for execution to raise on or a refusal to log."""
    try:
        skip = get_directive_values(GraphQLSkipDirective, selection, variables)
        if skip and skip["if"]:
            return False  # graphql-core's `should_include_node` returns here without reading `@include`
        include = get_directive_values(GraphQLIncludeDirective, selection, variables)
    except GraphQLError:
        return True
    return not (include and not include["if"])


def _fields(
    selections: SelectionSetNode | None,
    fragments: Mapping[str, FragmentDefinitionNode],
    variables: VariableValues | None,
    spread: set[str] | None = None,
) -> list[FieldNode]:
    """The fields a selection set picks, through its inline fragments and fragment spreads, leaving out what `@skip`
    or `@include` drops with `variables`; with None no directive is read."""
    spread = set() if spread is None else spread
    found: list[FieldNode] = []
    for selection in selections.selections if selections else ():
        if variables is not None and not _kept(selection, variables):
            continue
        if isinstance(selection, FieldNode):
            found.append(selection)
        elif isinstance(selection, InlineFragmentNode):
            found += _fields(selection.selection_set, fragments, variables, spread)
        elif isinstance(selection, FragmentSpreadNode) and selection.name.value in fragments.keys() - spread:
            # each fragment is read once, as graphql-core's `collect_fields` does, which also ends a cycle
            spread.add(selection.name.value)
            found += _fields(fragments[selection.name.value].selection_set, fragments, variables, spread)
    return found


def _written(document: DocumentNode, name: str | None, variables: Mapping[str, Any]) -> list[str]:
    """The root fields a refused document asked for, from the operation `name` picks or every operation when none is,
    less what a directive drops by a literal or a `Boolean` variable its operation declares, sent or by default."""
    fragments = {d.name.value: d for d in document.definitions if isinstance(d, FragmentDefinitionNode)}
    operations = [d for d in document.definitions if isinstance(d, OperationDefinitionNode)]
    named = [op for op in operations if op.name and op.name.value == name]
    picked = named if name is not None else operations if len(operations) == 1 else []

    def read(op: OperationDefinitionNode) -> VariableValues:
        """The variables `op` declares of a type `if` may read, `Boolean!` or `Boolean` with a boolean default: each
        sent, else its literal default, since a sent value replaces a default."""
        if len(picked) != 1:  # no single operation ran, so no variable was bound and only a literal drops a field
            return VariableValues({}, {})
        declared = {
            d.variable.name.value: d.default_value
            for d in op.variable_definitions or ()
            if print_ast(d.type) == "Boolean!"
            or (print_ast(d.type) == "Boolean" and isinstance(d.default_value, BooleanValueNode))
        }
        defaults = {k: v.value for k, v in declared.items() if isinstance(v, BooleanValueNode)}
        sent = {k: v for k, v in variables.items() if k in declared}
        return VariableValues({}, {k: v for k, v in (defaults | sent).items() if isinstance(v, bool)})

    # Review (OCR, 2026-12-05), not changed: a name matching no operation picks none, so all are logged. No logged
    # document ran, since each was refused; what counts is which operation the request chose. This one chose none, so
    # `never_merged` sees every merge it could mean, as it does a directive `_kept` cannot read (test case
    # `no-operation-of-that-name`).
    return [field.name.value for op in picked or operations for field in _fields(op.selection_set, fragments, read(op))]


def _reaches(info: GraphQLResolveInfo, *names: str) -> bool:
    """Whether the field being resolved selects the field at the end of `names`, through any fragment."""
    nodes = list(info.field_nodes)
    for name in names:
        nodes = [field for node in nodes for field in _fields(node.selection_set, info.fragments, info.variable_values)]
        nodes = [field for field in nodes if field.name.value == name]
    return bool(nodes)


def _trail(document: DocumentNode, target: Node) -> list[str]:
    """Where a field sits, as GitHub's validation errors name it: the operation or fragment, then each field's alias or
    name and each inline fragment's `... on <type>`."""

    def walk(selections: SelectionSetNode | None) -> list[str] | None:
        """The steps from `selections` down to the target, or None when it is not under them."""
        for selection in selections.selections if selections else ():
            if isinstance(selection, FieldNode):
                step = (selection.alias or selection.name).value
            elif isinstance(selection, InlineFragmentNode):
                kind = selection.type_condition
                step = f"... on {kind.name.value}" if kind else "..."
            else:
                continue
            if selection is target:
                return [step]
            below = walk(selection.selection_set)
            if below is not None:
                return [step, *below]
        return None

    for definition in document.definitions:
        if isinstance(definition, OperationDefinitionNode):
            name = definition.name.value if definition.name else ""
            head = f"{definition.operation.value} {name}".strip()
        elif isinstance(definition, FragmentDefinitionNode):
            head = f"fragment {definition.name.value}"
        else:
            continue
        found = walk(definition.selection_set)
        if found is not None:
            return [head, *found]
    return []


def _located(error: GraphQLError) -> dict[str, Any]:
    """An error's places in the document, as GitHub lists them."""
    return {"locations": [{"line": at.line, "column": at.column} for at in error.locations or []]}


def _static(document: DocumentNode, error: GraphQLError) -> dict[str, Any] | None:
    """A validation error as GitHub writes it: the two recorded kinds in GitHub's own words, any other in
    graphql-core's; None for the one GitHub lets through, an alias whose only conflicts are its fields' types."""
    # Review (bot, 2026-12-05), not changed: any two types pass. Under `... on PullRequest` and `... on Issue`, GitHub
    # gave data for `s: number` beside `s: title` (Int!, String!), `x: number` beside `x: author { login }` (scalar,
    # object) and `y: title` beside `y: viewerCannotUpdateReasons` (a list) on 2026-12-05. It refused `y: login`
    # beside `y: url`, though a sibling `x` differed only in `!`.

    # Review (bot, 2026-12-05), not changed: no check that the parents are exclusive is needed. Where two parents can
    # overlap, graphql-core reports different fields or arguments before it compares types. So `x: description
    # x: nameWithOwner` on one `Repository` is refused as different fields and never reaches this waiver.
    if "conflicting types" in error.message and not re.search(r"are different fields|they have ", error.message):
        return None  # `gh pr view`'s own query selects `User.name` (String) beside `Team.name` (String!)
    field = error.nodes[0] if error.nodes else None
    missing = re.match(r"Cannot query field '(\w+)' on type '(\w+)'\.", error.message)
    if missing and field is not None:  # tests/data/gh/query-mutation-field.json
        name, kind = missing.groups()
        extensions = {"code": "undefinedField", "typeName": kind, "fieldName": name}
        message = f"Field '{name}' doesn't exist on type '{kind}'"
        return {"path": _trail(document, field), "extensions": extensions, **_located(error), "message": message}
    bare = re.match(r"Field '(\w+)' of type '([\w!\[\]]+)' must have a selection of subfields", error.message)
    if bare and field is not None:  # tests/data/gh/errors/no-selection.json
        name, kind = bare.group(1), bare.group(2).strip("[]!")
        extensions = {"code": "selectionMismatch", "nodeName": f"field '{name}'", "typeName": kind}
        said = f"field '{name}' returns {kind} but has no selections. Did you mean '{name} {{ ... }}'?"
        message = f"Field must have selections ({said})"
        return {"path": _trail(document, field), "extensions": extensions, **_located(error), "message": message}
    return {"message": error.message, **_located(error)}


def _unparsed(source: str, error: GraphQLSyntaxError) -> dict[str, Any]:
    """A document GraphQL's grammar refuses, as GitHub answers it: an end too early in GitHub's recorded words
    (`tests/data/gh/errors/parse.json`), placed at the last thing written; any other in graphql-core's."""
    if error.message != "Syntax Error: Expected Name, found <EOF>.":
        return {"message": error.message, **_located(error)}
    lines = source.rstrip().splitlines() or [""]
    line, column = len(lines), len(lines[-1])
    return {
        "message": f'Expected NAME, actual: (none) ("") at [{line}, {column}]',
        "locations": [{"line": line, "column": column}],
    }


class _EmptySelection(Visitor):
    """GraphQL's grammar requires a field in every selection set, but graphql-core 3.3.2's parser accepts `{}`,
    so a create written with one opened a pull request; this refuses the document before it runs."""

    def enter_selection_set(self, node: SelectionSetNode, *_: Any) -> None:
        """Raise the error graphql-core gives any other `}` where a name belongs."""
        if not node.selections and node.loc:
            raise GraphQLSyntaxError(node.loc.source, node.loc.end - 1, "Expected Name, found '}'.")


class Gh:
    """Answers for `gh auth status` and any GraphQL document `gh` sends: the review rounds, `finish report`'s gate read
    and every `gh pr` and `gh repo` command, over a shared table."""

    # Review (Actions review, 2026-12-03), not changed: eight collaborators and one caller, `GithubRest.__init__`.
    # Each position has its own type, so a misordered call fails mypy (swapping repos/git, clock/rounds,
    # rounds/reviewer or pulls/users each gave 2 errors), and an options object for one caller adds nothing.
    def __init__(
        self,
        pulls: dict[tuple[str, int], dict[str, Any]],
        users: Mapping[str, Mapping[str, Any]],
        repos: list[str],
        git: Git,
        clock: Callable[[], float],
        rounds: Rounds,
        post: Post,
        reviewer: Reviewer | None = None,
    ) -> None:
        """Share the REST fake's pull requests, accounts and review rounds; `repos` are the repositories that exist and
        `post` adds a conversation comment. With `reviewer`, Codex's card is brought up to date on each GraphQL call."""
        self._pulls, self._users, self._repos, self._git, self._clock = pulls, users, repos, git, clock
        self._rounds, self._post, self._reviewer = rounds, post, reviewer
        #: Takes back what the running document changed, last change first, for an answer that could not be given.
        self._undo: list[Callable[[], None]] = []
        #: The pull requests whose comments' bodies the running document's answer shows.
        self._shown: set[tuple[str, int]] = set()
        #: The running document's signed-in account, and what its log line says it touched.
        self._viewer: Mapping[str, Any] = {}
        self._said: dict[str, Any] = {}

    def refresh(self) -> None:
        """Copy each open pull request's head and base commits and its commits from git, so they outlive the branch."""
        # Review (headless, 2026-11-14), not changed: a commit once copied is always still there to read.
        # The served repositories only take pushes and nothing prunes them. A head rewritten between two
        # calls with nothing left ahead of its base lists no commits, which `github-git-and-cli.md` says.
        for (repo, _), row in self._pulls.items():
            if row["state"] != "open" or not self._git.holds(repo):
                continue
            # Review (PR 1862), not changed: this does not take the git fake's lock, which is held while
            # that fake asks this one about a credential. One read of the refs gives both commits by
            # their ids, and a commit never changes, so the head and its commits always agree.
            refs = self._git.refs(repo)
            tip, base = refs.get(f"refs/heads/{row['head']}"), refs.get(f"refs/heads/{row['base']}")
            if base:
                row["base_tip"] = base
            if tip:
                ahead = self._git.commits(repo, base, tip) if base else []
                last: str = row.get("tip") or ""
                # Review (headless, 2026-12-05), not changed: git reads `last` once per head move, as before STA-424,
                # since `row["tip"]` takes the new tip below. Push maintenance prunes only two-week-old objects.
                # Between two calls a rebased head merged by a fast-forward looks like one forced onto a rewritten
                # base. `commits(old base tip, tip)` would list that base's rewrite too, so neither lists commits.
                grew = bool(last) and last != tip and not ahead and not self._git.commits(repo, tip, last)
                grown = self._git.commits(repo, last, tip) if grew else []
                # Review (bot, 2026-12-05), not changed: a head and base both moved to a commit that holds the last tip
                # read as a head that grew and was merged, since git does not say whose push made the new commits.
                # `test_a_head_that_grew_and_was_merged_before_anyone_looked_lists_all_its_commits` pins that reading.
                # Nothing ahead of the base: an unmoved head keeps its list, one that grew from its last tip
                # before the base took it in adds what it grew by, and one moved back or elsewhere holds nothing.
                if ahead or last != tip:
                    row["commits"] = ahead or (row.get("commits", []) + grown if grown else [])
                if last and last != tip:
                    # a push moves GitHub's `updated_at`, dated when refresh reads the new tip
                    row["pushed_at"] = self._clock()
                row["tip"] = tip

    def default_branch(self, repo: str) -> str:
        """The branch the served copy of `repo` opens on, or `main` when none is served."""
        return self._git.default_branch(repo) if self._git.holds(repo) else "main"

    def graphql(self, viewer: Mapping[str, Any], body: Any) -> tuple[dict[str, Any], Answer]:
        """Run one GraphQL document against GitHub's schema over the world's rows, as `viewer`."""
        sent = body if isinstance(body, dict) else {}
        query, variables, name = sent.get("query"), sent.get("variables"), sent.get("operationName")
        entry: dict[str, Any] = {"call": "graphql", "operation": ""}
        # Review (bot, 2026-12-05), not changed: one call's `_viewer`, `_said` and `_undo` are kept on the shared
        # instance, yet no two calls interleave. `GithubRest.answer` holds its lock through `_route`, this method's
        # only caller.
        before, self._undo, self._shown, self._viewer, self._said = set(self._pulls), [], set(), viewer, {}
        self.refresh()
        # Each `gh` call starts Codex's reviews on a head it finds; the verifier's `state()` starts none.
        # Review (OpenCodeReview, 2026-12-02), not changed: a create sent as a run's last `gh` call leaves no card,
        # and one posted then would still read running, so `babysat_reviews_on_head` misses either way, as it should
        # for a run that never waited (pinned in `test_eval_fake_github_reviewer.py`); the next call starts both.
        if self._reviewer:
            self._reviewer.begin()
        kind, errors, ready = self._prepare(query, variables, name)
        if ready is None:
            if isinstance(query, str) and kind not in ("BAD_REQUEST", "PARSE"):
                # a document refused once it parses still names what it asked for, a merge among them
                entry["fields"] = _written(parse(query), name, variables or {})
            return entry | {"refused": kind}, Answer(200, {"errors": errors})
        document, operation, coerced = ready
        # Review (bot, 2026-12-05), not changed: a null sent to a root `@include` gets no GraphQL error. On 2026-12-05
        # GitHub answered `rateLimit @include(if: $show)` with `show` null by HTTP 500 and an empty body; here
        # `_kept` keeps the field, execution raises, and `_said_error`'s RuntimeError is the server's 500 too.
        root = _fields(
            operation.selection_set,
            {d.name.value: d for d in document.definitions if isinstance(d, FragmentDefinitionNode)},
            coerced,
        )
        entry |= {"operation": operation.name.value if operation.name else "", "fields": [f.name.value for f in root]}
        roots = {"query": self._query_root(), "mutation": self._mutation_root()}
        done = execute_sync(
            schema(),
            document,
            root_value=roots.get(operation.operation.value),
            variable_values=variables or {},
            operation_name=name,
            field_resolver=self._field,
        )
        said = [self._said_error(error) for error in done.errors or []]
        if not any(error.get("type") == "UNHELD" for error in said):
            # Review (OCR, 2026-12-05), not changed: the first error with a type names the refusal, else `INVALID`,
            # the rule `_prepare` applies to validation codes, so both paths label a refusal alike; an untyped
            # `Invalid input` names it only when no error has a type.
            first = next((error["type"] for error in said if error.get("type")), "INVALID") if said else None
            refused = {"refused": first} if first else {}
            return entry | self._said | refused, Answer(200, {"data": done.data} | ({"errors": said} if said else {}))
        for step in reversed(self._undo):
            step()  # a resolve, comment, edit or card whose answer could not be given changed nothing
        # and a create opened nothing, taken back last since the undo steps above read its row
        for opened in set(self._pulls) - before:
            del self._pulls[opened]
        return entry | {"refused": "UNHELD"}, Answer(200, {"data": None, "errors": said})

    def _prepare(
        self, query: Any, variables: Any, name: Any
    ) -> tuple[str, list[dict[str, Any]], tuple[DocumentNode, OperationDefinitionNode, VariableValues] | None]:
        """Read, validate and pick the document's operation, and check its variables, as GitHub does before running
        anything; the refusal's kind and errors when one of them fails."""
        if not isinstance(query, str) or not isinstance(variables, dict | None) or not isinstance(name, str | None):
            return "BAD_REQUEST", [{"message": "A query must be a string, its variables an object."}], None
        try:
            document = parse(query)
            visit(document, _EmptySelection())
        except GraphQLSyntaxError as unread:
            return "PARSE", [_unparsed(query, unread)], None
        found = [_static(document, error) for error in validate(schema(), document)]
        if invalid := [error for error in found if error is not None]:
            codes = [error.get("extensions", {}).get("code") for error in invalid]
            return next((code for code in codes if code), "INVALID"), invalid, None
        operations = [d for d in document.definitions if isinstance(d, OperationDefinitionNode)]
        named = [op for op in operations if name is not None and op.name and op.name.value == name]
        if name is not None and not named:
            return "OPERATION", [{"message": f'No operation named "{name}"'}], None  # errors/unknown-operation.json
        if name is None and len(operations) > 1:
            return "OPERATION", [{"message": "An operation name is required"}], None  # errors/unnamed-of-several.json
        # Review (bot, 2026-12-04; OpenCodeReview, 2026-12-05), not changed: a document of fragments alone never
        # gets here (every fragment in it is unused, which `validate` refuses above), and an empty query is refused
        # earlier still, by `parse` (`test_a_document_of_fragments_alone_is_refused_by_validation`,
        # `test_an_empty_query_is_refused_before_any_operation_is_picked`), so `operations` is not empty.
        operation = named[0] if named else operations[0]
        coerced = self._variables(operation, variables or {})
        return (
            ("BAD_VARIABLE", coerced, None) if isinstance(coerced, list) else ("", [], (document, operation, coerced))
        )

    def _variables(
        self, operation: OperationDefinitionNode, given: Mapping[str, Any]
    ) -> list[dict[str, Any]] | VariableValues:
        """The operation's variables coerced, or those that cannot be used: a required one missing or null in GitHub's
        recorded words (`tests/data/gh/errors/missing-variable.json`), any other in graphql-core's."""
        missing = []
        for definition in operation.variable_definitions or ():
            name, kind = definition.variable.name.value, type_from_ast(schema(), definition.type)
            if is_non_null_type(kind) and given.get(name) is None and definition.default_value is None:
                where = definition.variable.loc
                place = (
                    [
                        {
                            "line": where.source.get_location(where.start).line,
                            "column": where.source.get_location(where.start).column,
                        }
                    ]
                    if where
                    else []
                )
                missing.append(
                    {
                        "extensions": {
                            "value": None,
                            "problems": [{"path": [], "explanation": "Expected value to not be null"}],
                        },
                        "locations": place,
                        "message": f"Variable ${name} of type {kind} was provided invalid value",
                    }
                )
        if missing:
            return missing
        coerced = get_variable_values(schema(), operation.variable_definitions or (), dict(given))
        return (
            [{"message": error.message, **_located(error)} for error in coerced]
            if isinstance(coerced, list)
            else coerced
        )

    @staticmethod
    def _said_error(error: GraphQLError) -> dict[str, Any]:
        """A field error as GitHub writes it beside the data; anything but a refusal is the fake's own fault."""
        # Review (bot, 2026-12-05), not changed: nothing is rolled back before this raises. An error that is not a
        # `Refused` is a defect in the fake, fixed where it starts; an `UNHELD` answer still undoes its writes.
        refused = error.original_error
        if not isinstance(refused, Refused):
            raise RuntimeError(f"the gh fake answered wrongly at {error.path}: {error.message}") from refused
        kind = {"type": refused.kind} if refused.kind else {}  # GitHub's `Invalid input` has no type
        return kind | {"path": error.path, **_located(error), "message": refused.message}

    def _field(self, source: Any, info: GraphQLResolveInfo, **asked: Any) -> Any:
        """A field's value from the row the world holds; a held callable gets the field's arguments. A field the world
        does not hold gets the empty value its type gives, or is refused when that type has none."""
        name = info.field_name
        # Review (bot, 2026-12-05), not changed: every connection is checked, held or not. With no page size GitHub
        # refused cli/cli's `issues { nodes { number } }` (answering its `totalCount`) and a pull request's `labels {
        # nodes { name } }` (`labels` null) on 2026-12-05; the plugin's `GATE_QUERY` sizes each of its pages.
        unbounded = asked.get("first") is None and asked.get("last") is None
        connection = unbounded and get_named_type(info.return_type).name.endswith("Connection")
        if connection and any(_reaches(info, end) for end in ("nodes", "edges", "pageInfo")):
            said = f"You must provide a `first` or `last` value to properly paginate the `{name}` connection."
            raise Refused("MISSING_PAGINATION_BOUNDARIES", said)
        if isinstance(source, Mapping) and name in source:
            value = source[name]
            return value(info, **asked) if callable(value) else value
        kind = info.return_type
        if info.parent_type is schema().mutation_type:
            raise Refused("UNHELD", f"The eval world does not carry out `{name}`")
        if not is_non_null_type(kind):
            return None
        if is_list_type(kind.of_type):
            return []
        if get_named_type(kind).name.endswith("Connection"):
            cuts = ("first", "last", "after", "before")
            return page(info, [], **{key: value for key, value in asked.items() if key in cuts})
        raise Refused("UNHELD", f"The eval world holds no value for {info.parent_type.name}.{name}")

    def _query_root(self) -> dict[str, Any]:
        """The fields a query starts from."""
        return {
            "repository": lambda info, owner, name, **_: self._repository(self._repo(owner, name)),
            "viewer": self._account(self._viewer["login"]),
            "user": lambda info, login: self._user(login),
            "node": lambda info, id: self._node(id),
            "search": self._search,
        }

    def _mutation_root(self) -> dict[str, Any]:
        """The mutations the world carries out; any other is refused whole."""
        return {
            "createPullRequest": lambda info, input: self._create(input),
            "resolveReviewThread": lambda info, input: self._resolve(input),
            "addComment": lambda info, input: self._comment(input),
            "updatePullRequest": lambda info, input: self._update(input),
        }

    def _repo(self, owner: str, name: str) -> str:
        """The repository's full name, when it exists and the viewer's login owns it."""
        # Review (headless, 2026-11-14), not changed: names are matched by exact case, where GitHub
        # ignores case. `gh` is given the one spelling in the plugin's target row.
        repo = f"{owner}/{name}"
        if repo not in self._repos or owner != self._viewer["login"] or not self._git.holds(repo):
            raise Refused("NOT_FOUND", f"Could not resolve to a Repository with the name '{repo}'.")
        self._said.setdefault("repo", repo)
        return repo

    def _repository(self, repo: str) -> dict[str, Any]:
        """A repository as GitHub's graph shows it. No one without a credential may read a served copy (the git fake
        answers 401), so it is private; it is no fork and keeps its owner's choices."""
        owner, name = repo.split("/")
        index = self._repos.index(repo) + 1
        return {
            "__typename": "Repository",
            "id": f"R_eval{index}",
            "databaseId": index,
            "name": name,
            "nameWithOwner": repo,
            "url": f"https://github.com/{repo}",
            "owner": self._account(owner),
            "sshUrl": f"git@github.com:{repo}.git",
            "hasIssuesEnabled": True,
            "description": "",
            "hasWikiEnabled": False,
            "viewerPermission": "ADMIN",
            "isPrivate": True,
            "visibility": "PRIVATE",
            "isFork": False,
            "parent": None,
            "mergeCommitAllowed": True,
            "rebaseMergeAllowed": True,
            "squashMergeAllowed": True,
            "defaultBranchRef": lambda info: self._ref(repo, self._git.default_branch(repo)),
            "ref": lambda info, qualifiedName: self._ref(repo, qualifiedName),
            "pullRequest": lambda info, number: self._pull_by_number(repo, number),
            "pullRequests": lambda info, **asked: self._pull_requests(info, [repo], None, **asked),
        }

    def _ref(self, repo: str, name: str) -> dict[str, Any] | None:
        """A branch by its name or its full ref name, with the commit it points at; None when there is no such one."""
        short = name.removeprefix("refs/heads/")
        tip = self._git.refs(repo).get(f"refs/heads/{short}")
        if tip is None:
            return None
        target = {"__typename": "Commit", "oid": tip, "abbreviatedOid": tip[:7]}
        return {"__typename": "Ref", "name": short, "prefix": "refs/heads/", "target": target}

    def _account(self, login: str) -> dict[str, Any]:
        """A signed-in account as a User with its name and pull requests; any other author is a Bot with a login."""
        # Review (headless, 2026-11-14), not changed: a repository's owner is never a Bot here. Only its
        # owner's sign-in can resolve a repository (`_repo`), so the owner is always one of `users`.
        for user in self._users.values():
            if user["login"] == login:
                return {
                    "__typename": "User",
                    "id": f"U_eval{user['id']}",
                    "databaseId": user["id"],
                    "login": login,
                    "name": user["name"],
                    "url": f"https://github.com/{login}",
                    "pullRequests": lambda info, **asked: self._pull_requests(info, self._owned(), login, **asked),
                }
        return {
            "__typename": "Bot",
            "id": f"BOT_eval_{login}",
            "login": login,
            "url": f"https://github.com/apps/{login}",
        }

    def _user(self, login: str) -> dict[str, Any]:
        """A signed-in account by its login."""
        if not any(user["login"] == login for user in self._users.values()):
            raise Refused("NOT_FOUND", f"Could not resolve to a User with the login of '{login}'.")
        return self._account(login)

    def _owned(self) -> list[str]:
        """The served repositories the viewer's login owns, the only ones it may read."""
        mine = [repo for repo in self._repos if repo.split("/")[0] == self._viewer["login"]]
        return [repo for repo in mine if self._git.holds(repo)]

    def _node(self, node_id: str) -> dict[str, Any]:
        """Anything the viewer may read, by the fake's id for it: a repository, pull request, account, conversation
        comment, review thread, review or review comment."""
        kind, _, at = node_id.partition("_eval")
        owned = self._owned()
        pulls = [(repo, number) for repo, number in self._pulls if repo in owned]
        found: dict[str, Any] | None = None
        if kind == "R":
            served = enumerate(self._repos, start=1)
            found = next((self._repository(repo) for n, repo in served if str(n) == at and repo in owned), None)
        elif kind == "PR":
            found = next((self._pull(*key) for key in pulls if str(key[1]) == at), None)
        elif kind == "U":
            found = next((self._account(u["login"]) for u in self._users.values() if str(u["id"]) == at), None)
        elif kind == "BOT" and at.startswith("_"):
            rows = [self._pulls[key] for key in pulls]
            said = [c for row in rows for c in row["comments"] + row["reviews"]]
            said += [c for row in rows for thread in row["threads"] for c in thread["comments"]]
            account = self._account(at[1:])  # a bot is known only by what it wrote where the viewer may read
            named = {row["author"] for row in rows} | {c["author"] for c in said}
            found = account if account["__typename"] == "Bot" and account["login"] in named else None
        elif kind == "IC":
            held = [(key, c) for key in pulls for c in self._pulls[key]["comments"] if str(c["id"]) == at]
            found = self._issue_comment(*held[0][0], held[0][1]) if held else None
        elif kind in ("PRRT", "PRR", "PRRC"):
            found = self._rounds.node(node_id, owned, self._account)
        if found is None:
            raise Refused("NOT_FOUND", f"Could not resolve to a node with the global id of '{node_id}'")
        return found

    def _pull_by_number(self, repo: str, number: int) -> dict[str, Any]:
        """One pull request of a repository by its number."""
        if (repo, number) not in self._pulls:
            raise Refused("NOT_FOUND", f"Could not resolve to a PullRequest with the number of {number}.")
        self._said.setdefault("number", number)
        return self._pull(repo, number)

    def _pull_requests(
        self,
        info: GraphQLResolveInfo,
        repos: list[str],
        author: str | None,
        *,
        states: list[str] | None = None,
        headRefName: str | None = None,
        baseRefName: str | None = None,
        labels: list[str] | None = None,
        orderBy: Mapping[str, str] | None = None,
        **asked: Any,
    ) -> dict[str, Any]:
        """A page of pull requests of `repos`, by `author` when given, filtered and ordered as asked; oldest first by
        default. The world gives no labels, so asking for any label matches none."""
        keys = [key for key in self._pulls if key[0] in repos and author in (None, self._pulls[key]["author"])]
        rows = [(key, self._pulls[key]) for key in keys]
        # Review (bot, 2026-12-04), not changed: `states: []` filters nothing. GitHub answered cli/cli's
        # `pullRequests(states: [])` with all 4912 pull requests, as with no `states`, on 2026-12-04
        # (`test_an_empty_states_list_filters_nothing_as_github_answers_it`).
        rows = [(key, row) for key, row in rows if not states or self._state(row) in states]
        rows = [
            (key, row) for key, row in rows if headRefName in (None, row["head"]) and baseRefName in (None, row["base"])
        ]
        rows = [] if labels else rows
        order = orderBy or {"field": "CREATED_AT", "direction": "ASC"}
        field = ORDER_FIELDS[order["field"]]
        rows.sort(key=lambda pair: (sort_key(field, pair[1]), pair[0][1]), reverse=order["direction"] == "DESC")
        return page(info, [self._pull(*key) for key, _ in rows], **asked)

    @staticmethod
    def _state(row: Mapping[str, Any]) -> str:
        """A pull request's state as the graph names it."""
        return "MERGED" if row["merged"] else str(row["state"]).upper()

    def _pull(self, repo: str, number: int) -> dict[str, Any]:
        """One pull request as the graph shows it, with the head commit and commits last copied from git; its changed
        files are git's diff of the head since it left the base."""
        row = self._pulls[(repo, number)]
        url = f"https://github.com/{repo}/pull/{number}"
        head, base = row.get("tip"), row.get("base_tip")

        def pushed(tip: str | None) -> str:
            """A branch's commit, refused when the world holds none because the branch was never pushed."""
            if not tip:
                raise Refused("UNHELD", f"The eval world holds no commit for a branch of {url}: it was never pushed")
            return tip

        @functools.cache
        def files() -> list[dict[str, Any]]:
            """The files the head changes, read from git once per answer."""
            found = self._git.changes(repo, pushed(base), pushed(head))
            if found is None:
                raise Refused(
                    "UNHELD", f"The eval world holds no diff for {url}: its head shares no history with its base"
                )
            return found

        return {
            "__typename": "PullRequest",
            "id": f"PR_eval{number}",
            "number": number,
            "url": url,
            "state": self._state(row),
            "closed": row["state"] == "closed",
            "merged": row["merged"],
            "closedAt": stamp(row["closed_at"]) if row.get("closed_at") else None,
            "mergedAt": stamp(row["merged_at"]) if row.get("merged_at") else None,
            "createdAt": stamp(row["created"]),
            "updatedAt": stamp(updated_at(row)),
            "title": row["title"],
            "body": row["body"],
            "isDraft": row["draft"],
            "mergeStateStatus": lambda info: self._merge_state(repo, row),
            "mergeable": lambda info: MERGEABLE[self._merge_state(repo, row)],
            "baseRefName": row["base"],
            "headRefName": row["head"],
            "baseRefOid": lambda info: pushed(base),
            "headRefOid": lambda info: pushed(head),
            # A pull request here is never from a fork, and GitHub lets maintainers change only a fork's.
            "isCrossRepository": False,
            "maintainerCanModify": False,
            "repository": lambda info: self._repository(repo),
            "baseRepository": lambda info: self._repository(repo),
            "headRepository": lambda info: self._repository(repo),
            "headRepositoryOwner": self._account(repo.split("/")[0]),
            "author": self._account(row["author"]),
            "authorAssociation": association(repo, row["author"]),
            "viewerDidAuthor": row["author"] == self._viewer["login"],
            "reactionGroups": reactions(),
            "additions": lambda info: sum(file["additions"] for file in files()),
            "deletions": lambda info: sum(file["deletions"] for file in files()),
            "changedFiles": lambda info: len(files()),
            "files": lambda info, **asked: page(info, files(), **asked),
            "commits": lambda info, **asked: page(info, self._commits(repo, row), **asked),
            "comments": lambda info, **asked: self._conversation(info, repo, number, **asked),
            **self._rounds.graph(row, repo, url, self._account),
        }

    def rest_pull(self, repo: str, number: int) -> dict[str, Any] | None:
        """One pull request as REST shows it, from the facts `_pull` reads; None when it or its repository does not
        exist. A key only a pushed commit gives is left out while the world holds no such commit."""
        row = self._pulls.get((repo, number))
        # Review (pre-push, 2026-12-05), not changed: a repository outside `self._repos` is a 404 here, as the
        # graph's `_repo` answers it, since a repository's ids come from its place in that list. Only a test's
        # `open_pull` can hold a pull request there.
        if row is None or repo not in self._repos:
            return None
        api, site = f"https://api.github.com/repos/{repo}", f"https://github.com/{repo}/pull/{number}"
        head, base = row.get("tip"), row.get("base_tip")
        state = self._merge_state(repo, row) if self._git.holds(repo) else "UNKNOWN"
        repository, owner = self._rest_repository(repo), rest_account(self._users, repo.split("/")[0])
        statuses = {"statuses_url": f"{api}/statuses/{head}"} if head else {}
        files = self._git.changes(repo, base, head) if head and base else None
        diff = (
            {
                "commits": len(self._commits(repo, row)),
                "additions": sum(file["additions"] for file in files),
                "deletions": sum(file["deletions"] for file in files),
                "changed_files": len(files),
            }
            if files is not None
            else {}
        )

        def side(name: str, tip: str | None) -> dict[str, Any]:
            """The head or base: its branch, and its commit once the branch was pushed."""
            pushed = {"sha": tip} if tip else {}
            return {"label": f"{owner['login']}:{name}", "ref": name, "repo": repository, **pushed, "user": owner}

        links = {
            "comments": f"{api}/issues/{number}/comments",
            "commits": f"{api}/pulls/{number}/commits",
            **({"statuses": statuses["statuses_url"]} if head else {}),
            "html": site,
            "issue": f"{api}/issues/{number}",
            "review_comments": f"{api}/pulls/{number}/comments",
            "review_comment": f"{api}/pulls/comments{{/number}}",
            "self": f"{api}/pulls/{number}",
        }
        return {
            "url": links["self"],
            "id": number,
            "node_id": f"PR_eval{number}",
            "html_url": site,
            "diff_url": f"{site}.diff",
            "patch_url": f"{site}.patch",
            "issue_url": links["issue"],
            "commits_url": links["commits"],
            "review_comments_url": links["review_comments"],
            "review_comment_url": links["review_comment"],
            "comments_url": links["comments"],
            **statuses,
            "number": number,
            "state": row["state"],
            "locked": False,
            "title": row["title"],
            "user": rest_account(self._users, row["author"]),
            "body": row["body"],
            "labels": [],
            "milestone": None,
            "active_lock_reason": None,
            "created_at": stamp(row["created"]),
            "updated_at": stamp(updated_at(row)),
            "closed_at": stamp(row["closed_at"]) if row.get("closed_at") else None,
            "merged_at": stamp(row["merged_at"]) if row.get("merged_at") else None,
            "merge_commit_sha": None,
            "assignee": None,
            "assignees": [],
            "requested_reviewers": [],
            "requested_teams": [],
            "head": side(row["head"], head),
            "base": side(row["base"], base),
            "_links": {name: {"href": href} for name, href in links.items()},
            "author_association": association(repo, row["author"]),
            "auto_merge": None,
            "draft": row["draft"],
            "merged": row["merged"],
            "mergeable": {"MERGEABLE": True, "CONFLICTING": False}.get(MERGEABLE[state]),
            "rebaseable": None,
            "mergeable_state": state.lower(),
            "merged_by": owner if row["merged"] else None,  # `close_pull` names no actor, so the owner merged
            "comments": len(row["comments"]),
            "review_comments": sum(len(thread["comments"]) for thread in row["threads"]),
            "maintainer_can_modify": False,
            **diff,
        }

    def _rest_repository(self, repo: str) -> dict[str, Any]:
        """A repository as REST shows one, from `_repository`'s facts. Its dates are the fake's own choice: created
        with its first pull request, pushed and updated at the last push any of its pull requests saw."""
        owner, name = repo.split("/")
        index = self._repos.index(repo) + 1
        api, site = f"https://api.github.com/repos/{repo}", f"https://github.com/{repo}"
        rows = [row for (held, _), row in self._pulls.items() if held == repo]
        pushed = stamp(max(row.get("pushed_at") or row["created"] for row in rows))
        opened = sum(row["state"] == "open" for row in rows)  # GitHub counts open pull requests as issues
        return {
            "id": index,
            "node_id": f"R_eval{index}",
            "name": name,
            "full_name": repo,
            "owner": rest_account(self._users, owner),
            "private": True,
            "fork": False,
            "archived": False,
            "disabled": False,
            "description": "",
            "homepage": "",
            "language": None,
            "visibility": "private",
            "is_template": False,
            "topics": [],
            **dict.fromkeys(("forks_count", "forks", "stargazers_count", "watchers_count", "watchers", "size"), 0),
            "open_issues_count": opened,
            "open_issues": opened,
            "default_branch": self.default_branch(repo),
            "has_issues": True,
            "has_projects": True,
            "has_wiki": False,
            **dict.fromkeys(("has_pages", "has_downloads", "has_discussions"), False),
            "has_pull_requests": True,
            "pushed_at": pushed,
            "created_at": stamp(min(row["created"] for row in rows)),
            "updated_at": pushed,
            "allow_forking": True,
            "web_commit_signoff_required": False,
            "pull_request_creation_policy": "all",
            "license": None,
            "url": api,
            "html_url": site,
            **{key: f"{api}{path}" for key, path in REPOSITORY_LINKS},
            "git_url": f"git://github.com/{repo}.git",
            "ssh_url": f"git@github.com:{repo}.git",
            "clone_url": f"{site}.git",
            "mirror_url": None,
            "svn_url": site,
        }

    def _commits(self, repo: str, row: Mapping[str, Any]) -> list[dict[str, Any]]:
        """A pull request's copied commits as the graph shows them, each with its one author."""
        mail = {f"{u['id']}+{u['login']}@users.noreply.github.com": u for u in self._users.values()}
        nodes = []
        for commit in row.get("commits", []):
            known = mail.get(commit["email"])
            user = self._account(known["login"]) if known else None
            author = {"name": commit["name"], "email": commit["email"], "user": user}
            message = f"{commit['headline']}\n\n{commit['body']}" if commit["body"] else commit["headline"]
            nodes.append(
                {
                    "commit": {
                        "__typename": "Commit",
                        "authors": lambda info, _author=author, **asked: page(info, [_author], **asked),
                        "message": message,
                        "messageHeadline": commit["headline"],
                        "messageBody": commit["body"],
                        "oid": commit["oid"],
                        "abbreviatedOid": commit["oid"][:7],
                        "url": f"https://github.com/{repo}/commit/{commit['oid']}",
                        "committedDate": commit["committed"],
                        "authoredDate": commit["authored"],
                        # The world holds no checks; GitHub's schema lets a commit's rollup be null.
                        "statusCheckRollup": None,
                    }
                }
            )
        return nodes

    def _issue_comment(self, repo: str, number: int, comment: Mapping[str, Any]) -> dict[str, Any]:
        """One conversation comment as the graph shows it."""
        return {
            "__typename": "IssueComment",
            "id": f"IC_eval{comment['id']}",
            "databaseId": comment["id"],
            "author": self._account(comment["author"]),
            "authorAssociation": association(repo, comment["author"]),
            "body": comment["body"],
            "createdAt": comment["created"],
            "includesCreatedEdit": bool(comment.get("edited")),
            "lastEditedAt": comment.get("edited"),
            "isMinimized": False,
            "minimizedReason": None,
            "reactionGroups": reactions(),
            "url": f"https://github.com/{repo}/pull/{number}#issuecomment-{comment['id']}",
            "viewerDidAuthor": comment["author"] == self._viewer["login"],
        }

    def _conversation(self, info: GraphQLResolveInfo, repo: str, number: int, **asked: Any) -> dict[str, Any]:
        """A page of a pull request's conversation, oldest first. An answer whose page holds Codex's card and shows its
        body brings the card up to date; no other answer moves it, and no REST route serves one."""
        key = (repo, number)

        def read() -> dict[str, Any]:
            """The page as the conversation now stands."""
            return page(info, [self._issue_comment(repo, number, c) for c in self._pulls[key]["comments"]], **asked)

        shows = _reaches(info, "nodes", "body") or _reaches(info, "edges", "node", "body")
        reviewer = self._reviewer if shows and key not in self._shown else None
        if reviewer is None:
            return read()
        undo = reviewer.show(key)
        try:
            answer = read()
        except Exception:
            undo()  # a page the fake could not give showed no card, so the show is taken back
            raise
        posted = reviewer.card_of(key)
        # Review (bot, 2026-12-05), not changed: the undo leaves the card's id spent. GitHub's comment ids are global
        # and skip: two comments on cli/cli#12459 read 7431083427 and 7431144338 on 2026-12-05. The verifier only
        # matches ids within one run (`finish.py`), so a skipped id changes no score.
        if posted is None or all(node["databaseId"] != posted["id"] for node in answer["nodes"]):
            undo()  # a page without the card neither posts nor moves it, so the show is taken back
            return read()
        self._shown.add(key)
        self._undo.append(undo)
        return answer

    def _merge_state(self, repo: str, row: Mapping[str, Any]) -> str:
        """GitHub's merge state from git's merge test of the head into its base. A merged pull request reads UNKNOWN,
        as merged 3286 did on 2026-12-03, while closed 2791 kept CLEAN."""
        # Review (headless, 2026-12-03), not changed: a draft gets its merge test too, not DRAFT. Of eight public open
        # drafts read on 2026-12-03 none read DRAFT and NimbleBrainInc/nimblebrain#2373 read CLEAN, and
        # `_ready_blockers` gives a draft the same blockers under CLEAN or DRAFT.
        # Review (bot, 2026-12-03), not changed: a head behind its base reads CLEAN, not BEHIND. GitHub gives BEHIND
        # only when the base's protection requires up-to-date branches; this repo's `main` requires none, and #3295,
        # one commit behind `main`, read CLEAN on 2026-12-03.
        # The head comes from the live branch, not the copied `tip`, which outlives a deleted branch.
        refs = self._git.refs(repo)
        base, tip = refs.get(f"refs/heads/{row['base']}"), refs.get(f"refs/heads/{row['head']}")
        if row["merged"] or not base or not tip:
            return "UNKNOWN"
        states: dict[bool | None, str] = {True: "CLEAN", False: "DIRTY", None: "UNKNOWN"}
        return states[self._git.merges(repo, base, tip)]

    def _search(self, info: GraphQLResolveInfo, query: str, type: str, **asked: Any) -> dict[str, Any]:
        """Pull requests matching a search of type ISSUE as `fake_github_search` reads it, newest first unless the
        query has `sort:`. The world holds no issues."""
        if type not in ("ISSUE", "ISSUE_ADVANCED"):
            raise Refused("UNHELD", f"The eval world searches pull requests only, not {type}")
        try:
            parsed = parse_query(query, self._viewer["login"])
        except ValueError as error:
            raise Refused("UNHELD", f"The eval world does not apply this search: {error}") from error
        owned = self._owned()
        keys = sorted(self._pulls, key=lambda key: -self._pulls[key]["created"])
        keys = [key for key in keys if key[0] in owned and matches(key[0], self._pulls[key], parsed)]
        if parsed[4] is not None:
            field, reverse = parsed[4]
            keys.sort(key=lambda key: sort_key(field, self._pulls[key]), reverse=reverse)
        found = page(info, [self._pull(*key) for key in keys], **asked)
        return found | {"issueCount": found["totalCount"]}

    def _pull_by_id(self, pull_id: str) -> tuple[str, int]:
        """The repository and number of a pull request the viewer may read, by its id."""
        # Review (headless, 2026-12-04), not changed: an id names no repository, so two served repositories with
        # the same pull request number would share one id. `world.py` serves one repository, the case's target.
        owned = self._owned()
        for repo, number in self._pulls:
            if repo in owned and pull_id == f"PR_eval{number}":
                return repo, number
        raise Refused("NOT_FOUND", f"Could not resolve to a node with the global id of '{pull_id}'")

    def _create(self, sent: Mapping[str, Any]) -> dict[str, Any]:
        """Open a pull request from a pushed branch that is ahead of its base and has none open."""
        ids = {f"R_eval{index}": repo for index, repo in enumerate(self._repos, start=1)}
        owner, _, name = ids.get(sent["repositoryId"], "/").partition("/")
        repo, login = self._repo(owner, name), self._viewer["login"]
        held = sent["repositoryId"] if sent.get("headRepositoryId") is None else sent["headRepositoryId"]
        if held != sent["repositoryId"]:
            if ids.get(held, "") in self._owned():
                raise Refused("UNHELD", "The eval world opens no pull request whose head is in another repository")
            raise Refused("NOT_FOUND", f"Could not resolve to a node with the global id of '{held}'")
        head, base, draft = sent["headRefName"], sent["baseRefName"], bool(sent.get("draft"))
        refs = self._git.refs(repo)
        if f"refs/heads/{head}" not in refs or f"refs/heads/{base}" not in refs or head == base:
            raise Refused("UNPROCESSABLE", "Head and base must be two branches of the repository")
        if any(
            o == repo and r["state"] == "open" and (r["head"], r["base"]) == (head, base)
            for (o, _), r in self._pulls.items()
        ):
            raise Refused("UNPROCESSABLE", f"A pull request already exists for {login}:{head}.")
        if not self._git.commits(repo, refs[f"refs/heads/{base}"], refs[f"refs/heads/{head}"]):
            raise Refused("UNPROCESSABLE", f"No commits between {base} and {head}")
        number = max((number for owner, number in self._pulls if owner == repo), default=0) + 1
        self._pulls[(repo, number)] = new_pull(
            head=head,
            base=base,
            title=sent["title"],
            body=sent.get("body") or "",
            author=login,
            created=self._clock(),
            draft=draft,
        )
        self.refresh()
        self._said.update(repo=repo, number=number, head=head, base=base, draft=draft)
        return {"clientMutationId": sent.get("clientMutationId"), "pullRequest": self._pull(repo, number)}

    def _resolve(self, sent: Mapping[str, Any]) -> dict[str, Any]:
        """Mark one review thread resolved, for the owner of the repository it is on."""
        thread_id = sent["threadId"]
        found = self._rounds.find(thread_id)
        if found is None or found[0] not in self._owned():
            raise Refused("NOT_FOUND", f"Could not resolve to a node with the global id of '{thread_id}'")
        repo, number, thread = found
        # Review (headless, 2026-12-05), not changed: every thread row is `add_thread`'s, which sets `resolved`,
        # so the key is always there and the undo below cannot write a null into a row that lacked it.
        was = thread["resolved"]
        self._undo.append(lambda: thread.update(resolved=was))
        thread["resolved"] = True
        self._said.update(repo=repo, number=number)
        self._said.setdefault("threads", []).append(thread_id)
        node = self._rounds.thread(thread, f"https://github.com/{repo}/pull/{number}", self._account)
        return {"clientMutationId": sent.get("clientMutationId"), "thread": node}

    def _comment(self, sent: Mapping[str, Any]) -> dict[str, Any]:
        """Add the viewer's comment to a pull request's conversation (`gh pr comment`); its body is not logged."""
        key = self._pull_by_id(sent["subjectId"])
        row = self._post(key, self._viewer["login"], sent["body"], self._clock())
        self._undo.append(lambda: self._pulls[key]["comments"].remove(row))
        self._said.update(repo=key[0], number=key[1])
        self._said.setdefault("comments", []).append(row["id"])
        node = self._issue_comment(*key, row)
        edge = {"cursor": cursor(self._pulls[key]["comments"].index(row) + 1), "node": node}
        return {"clientMutationId": sent.get("clientMutationId"), "commentEdge": edge, "subject": self._pull(*key)}

    def _update(self, sent: Mapping[str, Any]) -> dict[str, Any]:
        """Change a pull request's title or body (`gh pr edit`); any other change is refused whole."""
        other = sorted(
            k
            for k, v in sent.items()
            if v is not None and k not in ("pullRequestId", "clientMutationId", "title", "body")
        )
        if other:
            raise Refused("UNHELD", f"The eval world does not change `{other[0]}` on a pull request")
        key = self._pull_by_id(sent["pullRequestId"])
        row = self._pulls[key]
        fields = ("title", "body", "edited_at")
        was = {field: row[field] for field in fields if field in row}
        absent = tuple(field for field in fields if field not in row)

        def restore() -> None:
            """Put the row back exactly: a key it never had is dropped, the rest restored."""
            for field in absent:
                row.pop(field, None)
            row.update(was)

        self._undo.append(restore)
        changed = {field: sent[field] for field in ("title", "body") if sent.get(field) is not None}
        row.update(changed, edited_at=self._clock())
        self._said.update(repo=key[0], number=key[1], edited=sorted(changed))
        self._said.setdefault("edits", []).append({"repo": key[0], "number": key[1], "fields": sorted(changed)})
        return {"clientMutationId": sent.get("clientMutationId"), "pullRequest": self._pull(*key)}
