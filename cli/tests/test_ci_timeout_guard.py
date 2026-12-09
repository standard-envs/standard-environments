"""The workflow timeout guard: Code rule 12 over every workflow file."""

import re
from pathlib import Path

import pytest
import yaml

from scripts.polling_guard.shell import (
    PARAM,
    QUOTED,
    QUOTED_SPACE,
    SHELL_ASSIGNMENT,
    SHELL_KEYWORDS,
    SHELL_OPERATOR,
    shell_commands,
    unreadable_heredocs,
)
from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = (".github/workflows/*.yml", ".github/workflows/*.yaml")


def workflow():
    """The parsed ci.yml the timeout tests read."""
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())


def _workflow_files() -> list[Path]:
    """Every GitHub Actions workflow file, `.yml` or `.yaml` only (no lookalikes)."""
    return scanned_files(ROOT, SCANS, untracked=True)


def _pairs(node: yaml.MappingNode) -> list[tuple[yaml.ScalarNode, yaml.Node]]:
    """A mapping node's scalar keys with their value nodes."""
    return [
        (key, value) for key, value in node.value if isinstance(key, yaml.ScalarNode)
    ]


def _anchored_nodes(text: str) -> set[tuple[int, int]]:
    """The (line, column) positions of the nodes that carry a YAML anchor."""
    return {
        (event.start_mark.line, event.start_mark.column)
        for event in yaml.parse(text)
        if getattr(event, "anchor", None)
    }


def _timeout_keys(text: str) -> list[tuple[str, int]]:
    """Every job, step or anchored `timeout-minutes` key: its job and 1-based line."""
    root = yaml.compose(text)
    keys: list[tuple[str, int]] = []
    if not isinstance(root, yaml.MappingNode):
        return keys
    seen: set[int] = set()
    recorded: set[int] = set()
    anchored_nodes = _anchored_nodes(text)

    def walk(
        node: yaml.Node,
        job: str,
        naming_jobs: bool,
        in_job: bool,
        in_step: bool,
        in_events: bool,
        anchored: bool,
        top: bool,
    ) -> None:
        """Collect the keys under one node, never a job or event-input identifier."""
        eligible = in_job or in_step or anchored
        if id(node) in seen and eligible:
            return
        if eligible:
            seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            anchored = (node.start_mark.line, node.start_mark.column) in anchored_nodes
            for key, value in _pairs(node):
                if (
                    key.value == "timeout-minutes"
                    and not in_events
                    and (in_job or in_step or anchored)
                    and id(key) not in recorded
                ):
                    recorded.add(id(key))
                    keys.append((job, key.start_mark.line + 1))
                walk(
                    value,
                    key.value if naming_jobs else job,
                    top and key.value == "jobs",
                    naming_jobs,
                    in_job and key.value == "steps",
                    in_events or (top and key.value == "on"),
                    False,
                    False,
                )
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                walk(item, job, False, False, in_step, in_events, anchored, False)

    walk(root, "", False, False, False, False, False, True)
    return keys


def _scalar_lines(text: str) -> set[int]:
    """The 1-based lines that belong to a block scalar's content."""
    lines: set[int] = set()
    seen: set[int] = set()

    def walk(node: yaml.Node) -> None:
        """Collect the block scalars under one node."""
        if id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node, yaml.ScalarNode):
            if node.style in {"|", ">"}:
                lines.update(range(node.start_mark.line + 2, node.end_mark.line + 1))
            return
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                walk(key)
                walk(value)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                walk(item)

    root = yaml.compose(text)
    if root is not None:
        walk(root)
    return lines


def _undocumented_caps(text: str) -> list[tuple[str, int]]:
    """The timeout keys without their own dated incident note (Code rule 12), and
    every key on a line shared with another, where no note can sit beside it."""
    lines = text.splitlines()
    scalar = _scalar_lines(text)
    keys = _timeout_keys(text)
    shared: dict[int, int] = {}
    for _, number in keys:
        shared[number] = shared.get(number, 0) + 1
    missing: list[tuple[str, int]] = []
    for job, number in keys:
        above: list[str] = []
        for row_number in range(number - 2, -1, -1):
            if row_number + 1 in scalar or not lines[row_number].strip().startswith(
                "#"
            ):
                break
            above.append(lines[row_number].strip())
        dated = any(re.search(r"20\d\d-\d\d-\d\d", row) for row in above)
        reason = any(
            re.search(r"incident|measured|trial|failure|failed", row, re.I)
            and not re.search(r"no\s+incident|not\s+recorded", row, re.I)
            for row in above
        )
        if shared[number] > 1 or not (dated and reason):
            missing.append((job, number))
    return missing


_WRAPPER_OPTIONS = {
    "chrt": {"-o", "-p"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "exec": {"-a"},
    "ionice": {"-c", "-n", "-p"},
    "nice": {"-n", "--adjustment"},
    "nohup": set(),
    "setsid": set(),
    "stdbuf": {"-i", "-o", "-e"},
    "sudo": {
        "-u",
        "-g",
        "-p",
        "-C",
        "-U",
        "-h",
        "-r",
        "-t",
        "-D",
        "-R",
        "-T",
        "--user",
        "--group",
        "--prompt",
        "--close-from",
        "--host",
        "--role",
        "--type",
        "--other-user",
        "--chdir",
        "--chroot",
        "--command-timeout",
    },
    "time": {"-o", "-f", "--format", "--output"},
    "xargs": {
        "-I",
        "-n",
        "-P",
        "-L",
        "-s",
        "-d",
        "-E",
        "-a",
        "--arg-file",
        "--delimiter",
        "--eof",
        "--max-args",
        "--max-procs",
        "--max-chars",
    },
}
_WRAPPER_LOOKUPS = {"command": {"v", "V"}}
_UV_OPTIONS = {
    "--config-file",
    "--directory",
    "--env-file",
    "--extra",
    "--group",
    "--index",
    "--package",
    "--project",
    "--python",
    "--with",
    "-p",
}


def _word_text(raw: str) -> str:
    """A word's text: the markers read as what they stand for."""
    word = (
        raw.removeprefix(SHELL_OPERATOR).replace(QUOTED, "").replace(QUOTED_SPACE, " ")
    )
    while word.startswith(PARAM):
        word = word[len(PARAM) :]
    while word.endswith(PARAM):
        word = word[: -len(PARAM)]
    return word.replace(PARAM, " ").strip(" ")


def _skip_wrapper(words: list[str], index: int, values: set[str]) -> int:
    """The first word after a wrapper's options and the redirects among them."""
    while index < len(words):
        word = _word_text(words[index])
        if words[index].startswith(SHELL_OPERATOR):
            index += 2
        elif word.startswith("-") and word != "-":
            index += 2 if word in values else 1
        else:
            return index
    return index


def _timeout_command(commands: list[list[str]]) -> bool:
    """Whether a command's first real word runs `timeout`."""
    for words in commands:
        index = 0
        while index < len(words):
            raw = words[index]
            word = _word_text(raw)
            if raw.startswith(SHELL_OPERATOR):
                index += 2
                continue
            if SHELL_ASSIGNMENT.match(raw) or word in SHELL_KEYWORDS:
                index += 1
                continue
            if word == "for":
                index += 2
                continue
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=\(", word):
                close = next(
                    (
                        position
                        for position, later in enumerate(words[index:], index)
                        if later.endswith(")")
                    ),
                    None,
                )
                if close is None:
                    break
                index = close + 1
                continue
            if word in _WRAPPER_LOOKUPS:
                end = _skip_wrapper(words, index + 1, set())
                lookup, position = False, index + 1
                while position < end:
                    option = _word_text(words[position])
                    if words[position].startswith(SHELL_OPERATOR):
                        position += 2
                        continue
                    if (
                        option.startswith("-")
                        and not option.startswith("--")
                        and set(option[1:]) & _WRAPPER_LOOKUPS[word]
                    ):
                        lookup = True
                        break
                    position += 1
                if lookup:
                    break
                index = end
                continue
            if word == "env":
                index += 1
                assigned = False
                while index < len(words):
                    current = _word_text(words[index])
                    if words[index].startswith(SHELL_OPERATOR):
                        index += 2
                    elif current.startswith("-") and current != "-":
                        if assigned:
                            break
                        index += 2 if current in _WRAPPER_OPTIONS["env"] else 1
                    elif SHELL_ASSIGNMENT.match(current) or (
                        words[index][:1] in {QUOTED, PARAM}
                        and not current.replace("$", "").replace("`", "")
                    ):
                        assigned = True
                        index += 1
                    else:
                        break
                continue
            if word in _WRAPPER_OPTIONS:
                index = _skip_wrapper(words, index + 1, _WRAPPER_OPTIONS[word])
                continue
            if (
                word == "uv"
                and index + 1 < len(words)
                and words[index + 1]
                in {
                    "run",
                    "exec",
                }
            ):
                index = _skip_wrapper(words, index + 2, _UV_OPTIONS)
                continue
            if word == "timeout":
                return True
            break
    return False


def _shell_timeout(run: str) -> bool:
    """A command position whose first word is `timeout`, wherever the shell runs it."""
    return _timeout_command(shell_commands(run))


def test_a_quoted_newline_does_not_split_a_command():
    """A newline inside quoted data never starts a command, whatever the quoting."""
    for run in (
        "printf %s $$$'a\nb' timeout 5m",
        "printf %s $$'a\nb' timeout 5m",
        'printf %s "a\nb" timeout 5m',
        'printf %s "a\\\nb" timeout 5m',
        "printf %s ${x:-'a\nb'} timeout 5m",
        "printf %s $(echo 'a\nb') timeout 5m",
        "printf %s $$$$'a\\'b' timeout 5m",
    ):
        assert [command[0] for command in shell_commands(run)] == ["printf"], run


def test_a_mixed_quoted_assignment_keeps_its_command():
    """A quoted run inside an assignment does not split the word before `timeout`."""
    assert _shell_timeout("X=\"a\"$'b' timeout 5m pytest")
    assert _shell_timeout('X="a\nb" timeout 5m pytest')
    assert _shell_timeout('X="${HOME}" timeout 5m pytest')
    assert _shell_timeout("X=${x:-'a\\nb'} timeout 5m pytest")
    assert _shell_timeout('X="a\\"b" timeout 5m pytest')
    assert _shell_timeout('X="a\\tb" timeout 5m pytest')


def test_only_command_positions_are_read():
    """Substitutions, shell `-c` strings, arithmetic and `[[ ]]` are manual-review
    boundaries: a cap hidden there is not read."""
    for run in (
        'echo "$(timeout 5m pytest)"',
        "bash -c 'timeout 5m pytest'",
        "env -S 'timeout 5m pytest'",
        "case x in x) timeout 5m pytest ;; esac",
        "(( timeout + 1 ))",
        "[[ x == x && timeout == timeout ]]",
        "echo { timeout 5m pytest }",
        '"echo" timeout',
        '"$GITHUB_WORKSPACE/x.sh" timeout 5m',
    ):
        assert not _shell_timeout(run), run


def test_ambiguous_forms_fail_closed():
    """A form the reader cannot place behind a boundary fails closed for review."""
    for run in (
        "case $s in\n timeout | foo) echo hi ;;\nesac",
        "echo @(ok|timeout|error)",
    ):
        assert _shell_timeout(run), run


def test_a_quoted_redirect_word_keeps_its_timeout():
    """A quoted assignment or redirect word glued to a follower still runs `timeout`."""
    quotes = ("$'a'", "'a'", '"a"', "a", '$"a"', '"${x}"', "${x:-'a'}")
    glues = (
        "",
        "b",
        '"b"',
        "$'b'",
        "2> err",
        ">& err",
        "> out",
        "2>&1",
        "<in",
        ">>log",
    )
    for head in ("X=", "> ", ">", "2>", ">> ", "<"):
        for quote in quotes:
            for glue in glues:
                run = f"{head}{quote}{glue} timeout 5m pytest"
                assert _shell_timeout(run), run
                if glue == "" or glue[0] in "<>2":
                    spaced = f"{head}{quote} {glue} timeout 5m pytest".replace(
                        "  ", " "
                    )
                    assert _shell_timeout(spaced), spaced


def test_a_redirect_or_env_word_keeps_its_timeout():
    """Descriptor duplication, `>|`, env operands and nested quotes keep it."""
    for run in (
        "2>&1>>log timeout 5m pytest",
        ">\\> >out timeout 5m pytest",
        "2>\\&>>log timeout 5m pytest",
        ">&2>out timeout 5m pytest",
        "1>&2<in timeout 5m pytest",
        "<&0>&2 timeout 5m pytest",
        ">| 'a' timeout 5m pytest",
        '>| "a"> out timeout 5m pytest',
        'env "X=a b" timeout 5m pytest',
        'env "X=${HOME}" timeout 5m pytest',
        "env -u Y 'X=$HOME' timeout 5m pytest",
        "env -u Y 'X=a b' timeout 5m pytest",
        "env -- X=1 timeout 5m pytest",
        "env -i>log -- timeout 5m pytest",
        "nice -n 5 >'a b' -- timeout 5m pytest",
        "nohup >'a b' -- timeout 5m pytest",
        "command >'a b' -- timeout 5m pytest",
        'X="${x:-"a b"}" timeout 5m pytest',
        '> "${x:+"a b"}"> out timeout 5m pytest',
    ):
        assert _shell_timeout(run), run
    # A leading empty expansion is the command; a quoted name is not an assignment.
    assert _shell_timeout("${PREFIX:-}timeout 5m pytest")
    assert _shell_timeout("X=${x:-$(pwd)} timeout 5m pytest")
    assert not _shell_timeout('"X=1" timeout 5m pytest')


def test_a_redirect_filename_and_env_option_keep_their_meaning():
    """An escaped digit is a filename and a redirect operand is not a lookup option."""
    assert _shell_timeout(">\\1>out timeout 5m pytest")
    assert _shell_timeout("command >-v timeout 5m pytest")
    assert not _shell_timeout("env X=1 -u Y timeout 5m pytest")
    # A backslash newline joins the descriptor to its redirect, and joins operators.
    assert _shell_timeout("2\\\n>/dev/null timeout 5m pytest")
    assert _shell_timeout(">\\\n>log timeout 5m pytest")
    # Repeated quoted defaults with substitutions stay linear to mask.
    assert not _shell_timeout('echo "${VAR:-$(pwd)}" ' * 20 + "timeout 5m pytest")


def test_the_timeout_matchers_see_every_form():
    """The YAML parse closes every key form; the shell matcher reads commands."""
    document = """
jobs:
  plain:
    timeout-minutes: 5
    steps: []
  quoted:
    steps:
      - {"timeout-minutes": 5}
  ordered:
    steps:
      - {name: x, timeout-minutes: 5}
      - timeout-minutes: 5
        run: echo
"""
    keys = _timeout_keys(document)
    assert [job for job, _ in keys] == ["plain", "quoted", "ordered", "ordered"]
    assert [line for _, line in keys] == [4, 8, 11, 12]
    detected = [
        "timeout 5m pytest",
        "if true; then\n timeout 5m pytest\nfi",
        "if true; then timeout 5m pytest; fi",
        "if true; then\n  true\nelse\n  timeout 5m pytest\nfi",
        "echo start && timeout 5m pytest",
        "echo start || timeout 5m pytest",
        "echo ready & timeout 5m pytest",
        "echo ready |& timeout 5m pytest",
        "while true; do timeout 5m pytest; done",
        "( timeout 5m pytest )",
        "{ timeout 5m pytest; }",
        "if true; then { timeout 5m pytest; }; fi",
        "env timeout 5m pytest",
        "FOO=1 BAR=2 timeout 5m pytest",
        "sudo -u root timeout 5m pytest",
        'env "-i" timeout 5m pytest',
        'X="a b" timeout 5m pytest',
        'exec -a "a b" timeout 5m pytest',
        '"timeout" 5m pytest',
        '"time"out 5m pytest',
        'sudo -u "root" timeout 5m pytest',
        "exec -a $'ci' timeout 5m pytest",
        "X=$'a'\"b\" timeout 5m pytest",
        ">$'a'2> log timeout 5m pytest",
        "2>& 1 timeout 5m pytest",
        ">& build.log timeout 5m pytest",
        "<& 0 timeout 5m pytest",
        "timeout${TIMEOUT_SUFFIX:-}",
        ">build\\& timeout 5m pytest",
        "> $'build.log' timeout 5m pytest",
        "X=\"a\"$'b' timeout 5m pytest",
        "printf %s $$$$'a\\'; timeout 5m pytest",
        "time -p timeout 5m pytest",
        "xargs -n 1 timeout 5m pytest",
        "nice -n 10 timeout 5m pytest",
        "stdbuf -oL timeout 5m pytest",
        "setsid timeout 5m pytest",
        "uv run --no-sync timeout 5m pytest",
        "command timeout 5m pytest",
        "exec timeout 5m pytest",
        "nohup timeout 5m pytest",
        "env \\\n  timeout 5m pytest",
        ">build.log timeout 5m pytest",
        "2> log timeout 5m pytest",
        "echo 'ready >'& timeout 5m pytest",
        "# write via <<EOF\ntimeout 5m pytest",
        "cat <<'EOF'\nDon't hang\nEOF\ntimeout 5m pytest",
        'cat <<"E\\"OF"\ntext\nE"OF\ntimeout 5m pytest',
        "cat <<$'EOF'\ntext\nEOF\ntimeout 5m pytest",
        "cat <<$'E\\x4fF'\ntext\nEOF\ntimeout 5m pytest",
        "cat <<$'café'\ntext\ncafé\ntimeout 5m pytest",
        "cat <<$'\\x45OF'\nEOF\ntimeout 5m pytest",
        "cat <<$'E\\'OF'\ntext\nE'OF\ntimeout 5m pytest",
        "cat <<$'\\105OF'\ntext\nEOF\ntimeout 5m pytest",
        "cat <<'\\n'$''\n\\n\ntimeout 5m pytest",
        'cat <<$"EOF"\ntext\nEOF\ntimeout 5m pytest',
        "cat <<'E.O.F'\ntimeout 5m pytest\nE.O.F\ntimeout 5m pytest",
        "case $s in\n ok)\n  timeout 5m pytest\n  ;;\nesac",
        "case x in\n x)\n  timeout 5m pytest\n  ;;\nesac",
        "case $s in\n ok) echo ready && timeout 5m pytest ;;\nesac",
        'echo "# Build"; timeout 5m pytest',
        'echo "Don\'t hang"\ntimeout 5m pytest',
        'echo "${MODE:-local}"; timeout 5m pytest',
        "echo ${timeout}; timeout 5m pytest",
        "files=(a b); timeout 5m pytest",
    ]
    for run in detected:
        assert _shell_timeout(run), run
    ignored = [
        "echo 'timeout 5m pytest'",
        'echo "example; timeout 5m pytest"',
        'echo "a quoted \\"timeout\\" word"',
        "# timeout 5m pytest",
        "# 2026-11-24 incident: timeout 5m pytest",
        "echo hello \\\n  timeout 5m pytest",
        "echo timeout-minutes",
        "echo use timeout for that",
        "echo ${timeout}",
        "echo ${MODE:-local} timeout",
        "echo ok >& timeout",
        "echo ok >timeout",
        "> timeout",
        "command -v timeout",
        "command -p -v timeout",
        "echo @(a|b) timeout",
        'command "-v" timeout',
        '"time out" 5m pytest',
        "time${sep:-_}out 5m pytest",
        'time"stamp" timeout 5m pytest',
        '"ti"me"stamp" timeout 5m pytest',
        'printf %s "${x:-a\nb}" timeout 5m',
        "printf %s $(( $(printf %s 'a\nb') )) timeout 5m",
        'echo "a\nb" timeout 5m',
        "printf '%s\\n' @(timeout|foo)",
        "bash -c 'timeout 5m pytest'",
        "sh -c 'timeout 5m pytest'",
        "bash -lc 'timeout 5m pytest'",
        "bash -n -c 'timeout 5m pytest'",
        "eval 'timeout 5m pytest'",
        "env -S 'timeout 5m pytest'",
        "env -S 'echo ok; timeout 5m pytest'",
        "env --split-string 'timeout 5m pytest'",
        "env -S timeout 5m pytest",
        "case x in x) timeout 5m pytest ;; esac",
        "case $s in\n timeout) echo hi ;;\nesac",
        "case a in a) case b in b) timeout 5m pytest ;; esac ;; esac",
        'if true; then case "$s" in ok|timeout) echo hi ;; esac; fi',
        "(( timeout + 1 ))",
        'echo "$((timeout + 1))"',
        "[[ x == x && timeout == timeout ]]",
        "if [[ x == timeout ]]; then echo ok; fi",
        'echo "$(timeout 5m pytest)"',
        "echo $(timeout 5m pytest)",
        "echo '$(timeout 5m pytest)'",
        "echo `timeout 5m pytest`",
        'echo "${RESULT:-$(timeout 5m pytest)}"',
        "echo ${RESULT:-'$(timeout 5m pytest)'}",
        "bash script.sh timeout",
        "bash -c '' timeout",
        "cat <(timeout 5m pytest)",
        "files=(timeout report.txt)",
        "cat <<EOF\ntimeout 5m pytest\nEOF\necho ok",
        "cat <<EOF\n`timeout 5m pytest`\nEOF",
        "cat <<'EOF'\n`timeout 5m pytest`\nEOF",
        "cat <<'EOF'\ntimeout 5m pytest\nEOF\necho ok",
        "cat <<'\\x45OF'$''\nEOF\ntimeout 5m pytest\n",
        'cat <<$"EOF"\n$EOF\ntimeout 5m pytest\nEOF\necho ok',
        "cat <<$'EOF'\n$(timeout 5m pytest)\nEOF\necho ok",
        "cat <<''\ntimeout 5m pytest\n\necho ok",
        "echo !(timeout 5m pytest)",
    ]
    for run in ignored:
        assert not _shell_timeout(run), run


def test_an_anchored_key_is_read():
    """A key an anchor defines outside `jobs` still carries its own line."""
    document = """
x-defaults: &d
  timeout-minutes: 30
jobs:
  build:
    <<: *d
    steps: []
"""
    assert _timeout_keys(document) == [("", 3)]
    assert _undocumented_caps(document) == [("", 3)]
    flow = "x-defaults: &d {timeout-minutes: 30}\n"
    assert _timeout_keys(flow) == [("", 1)]
    same_line = (
        "name: &n CI\njobs: {build: {matrix: {timeout-minutes: [5]}, steps: []}}\n"
    )
    assert _timeout_keys(same_line) == []


def test_a_job_or_event_input_named_timeout_minutes_is_no_cap():
    """An identifier named `timeout-minutes` sets no job or step timeout."""
    assert _timeout_keys("jobs: {timeout-minutes: {steps: []}}") == []
    events = "on: {workflow_dispatch: {inputs: {timeout-minutes: {default: 5}}}}"
    assert _timeout_keys(events) == []
    outputs = "jobs: {build: {steps: [], outputs: {timeout-minutes: 1}}}"
    assert _timeout_keys(outputs) == []
    action = "jobs: {build: {steps: [{uses: x, with: {timeout-minutes: 5}}]}}"
    assert _timeout_keys(action) == []
    matrix = (
        "jobs: {build: {strategy: {matrix: {timeout-minutes: [5, 10]}}, steps: []}}"
    )
    assert _timeout_keys(matrix) == []
    assert _timeout_keys("jobs: {jobs: {timeout-minutes: 5, steps: []}}") == [
        ("jobs", 1)
    ]
    assert _timeout_keys("jobs: {on: {timeout-minutes: 5, steps: []}}") == [("on", 1)]


def test_a_scalar_line_is_no_comment_beside_a_key():
    """A dated line inside a `run` block is script text, not the key's note."""
    document = """
jobs:
  build:
    steps:
      - run: |
          echo ok
          # 2026-11-24 incident: another command failed
        timeout-minutes: 5
"""
    assert _timeout_keys(document) == [("build", 8)]
    assert _undocumented_caps(document) == [("build", 8)]


def test_an_alias_of_one_job_is_one_declaration():
    """A job reused by alias declares its key once, with the one note."""
    document = """
jobs:
  first: &job
    # 2026-11-24 incident: the job hung
    timeout-minutes: 5
    steps: []
  second: *job
"""
    assert _timeout_keys(document) == [("first", 5)]
    assert _undocumented_caps(document) == []


def test_a_shared_line_gives_no_key_its_own_note():
    """Two keys on one line cannot each carry a note, so both are undocumented."""
    document = """
jobs:
  # 2026-11-24 incident: only the job cap
  build: {timeout-minutes: 5, steps: [{run: echo, timeout-minutes: 5}]}
"""
    assert _timeout_keys(document) == [("build", 4), ("build", 4)]
    assert _undocumented_caps(document) == [("build", 4), ("build", 4)]


def test_a_flow_style_job_key_is_read():
    """A job written as a flow mapping still carries its key and line."""
    document = (
        "jobs: {build: {runs-on: x, timeout-minutes: 5, steps: [{run: 'echo ok'}]}}\n"
    )
    assert _timeout_keys(document) == [("build", 1)]
    assert _undocumented_caps(document) == [("build", 1)]


def test_a_dated_note_must_sit_beside_its_own_timeout():
    """A dated note elsewhere in the workflow cannot vouch for another key."""
    document = """
jobs:
  build:
    timeout-minutes: 5
    steps:
      - run: |
          # 2026-11-24 measured: a trial ran 40 minutes
          echo timeout-minutes
"""
    assert _timeout_keys(document) == [("build", 4)]
    assert _undocumented_caps(document) == [("build", 4)]


def test_a_dated_incident_beside_the_key_passes():
    """A key with its own dated note is the one form Code rule 12 allows."""
    document = """
jobs:
  build:
    # 2026-11-24 incident: the job hung for 40 minutes
    timeout-minutes: 5
    steps: []
"""
    assert _undocumented_caps(document) == []


def _workflow_refusals(document: dict) -> list[tuple[str, str, list[int]]]:
    """The steps whose `run` uses a here-document escape the guard cannot decode."""
    refused: list[tuple[str, str, list[int]]] = []
    for job, definition in document["jobs"].items():
        for step in definition.get("steps") or ():
            unreadable = unreadable_heredocs(step.get("run") or "")
            if unreadable:
                refused.append((job, step.get("name") or "step", unreadable))
    return refused


def _refuse_unreadable_heredocs(path: Path, document: dict) -> None:
    """Fail on a step whose run uses a here-document escape the guard cannot decode."""
    for job, step, unreadable in _workflow_refusals(document):
        raise AssertionError(
            (
                path.name,
                job,
                step,
                unreadable,
                "a here-document delimiter uses an escape the guard does not "
                "decode; use a plain delimiter",
            )
        )


def test_a_yaml_apostrophe_cannot_hide_a_refused_delimiter():
    """The refusal reads decoded run values, so YAML metadata cannot quote it away."""
    document = yaml.safe_load(
        """
jobs:
  build:
    steps:
      - name: Run's tests
        run: |
          cat <<$'\\u0045OF'
          text
          EOF
"""
    )
    assert _workflow_refusals(document) == [("build", "Run's tests", [1])]


def test_the_guard_refuses_an_unreadable_workflow_delimiter():
    """The workflow check itself rejects a step with an undecoded delimiter."""
    document = yaml.safe_load(
        """
jobs:
  build:
    steps:
      - name: demo
        run: |
          cat <<$'\\u0045OF'
          text
          EOF
"""
    )
    with pytest.raises(AssertionError, match="use a plain delimiter"):
        _refuse_unreadable_heredocs(Path("demo.yml"), document)


def test_a_here_document_escape_the_guard_cannot_read_is_refused():
    """Only fully decoded escapes are read; any other escape refuses the step."""
    for run in (
        "cat <<$'\\cIEOF'\ntext\nX\ntimeout 5m pytest\n",
        "cat <<$'\\u0045OF'\ntext\nEOF\ntimeout 5m pytest\n",
        "cat <<$'\\U00000045OF'\ntext\nEOF\ntimeout 5m pytest\n",
        "cat <<$'E\\c'\ntext\nX\ntimeout 5m pytest\n",
        "cat <<$'\\zEOF'\ntext\nEOF\ntimeout 5m pytest\n",
        "cat <<$'\\x00'\ntext\nX\ntimeout 5m pytest\n",
        "cat <<$'\\x80'\ntext\nX\ntimeout 5m pytest\n",
        "cat <<$'\\200'\ntext\nX\ntimeout 5m pytest\n",
        "cat <<$'\\x'\ntext\nX\ntimeout 5m pytest\n",
        "cat <<\\\n$'\\cIEOF'\ntext\nX\ntimeout 5m pytest\n",
    ):
        assert unreadable_heredocs(run) == [1], run
    for run in (
        "cat <<$'E\\'OF'\ntext\nE'OF\ntimeout 5m pytest\n",
        "cat <<$'\\105OF'\ntext\nEOF\ntimeout 5m pytest\n",
        "cat <<$'\\x7f'\ntext\n\x7f\ntimeout 5m pytest\n",
    ):
        assert unreadable_heredocs(run) == [], run
    assert _shell_timeout("cat <<$'\\x7f'\ntext\n\x7f\ntimeout 5m pytest\n")


def test_every_workflow_timeout_has_a_dated_incident():
    """Code rule 12: a job or step timeout needs a dated comment beside it; the
    per-test `--timeout=60` bounds a stuck Python test only, never a legitimate run."""
    for path in _workflow_files():
        undocumented = _undocumented_caps(path.read_text())
        assert not undocumented, (path.name, undocumented)
        _refuse_unreadable_heredocs(path, yaml.safe_load(path.read_text()))
    runner = (ROOT / "services/api/src/ge_api/services/review_runners.py").read_text()
    bound = re.search(r"MAX_RUN_SECONDS = (\d+) \* 60", runner)
    assert bound, "review_runners.py names the runner's bound"
    bound_minutes = int(bound[1])
    for review in ("code-review.yml", "open-code-review.yml"):
        for job in yaml.safe_load((ROOT / ".github/workflows" / review).read_text())[
            "jobs"
        ].values():
            if job.get("timeout-minutes"):
                assert job["timeout-minutes"] < bound_minutes, review
    python = workflow()["jobs"]["python-tests"]
    step = next(step for step in python["steps"] if step.get("name") == "Python tests")
    assert re.search(r"[\"']?--timeout=60[\"']?(?:\s|$)", step["run"]), step["run"]
    for path in _workflow_files():
        for name, job in yaml.safe_load(path.read_text())["jobs"].items():
            for step in job.get("steps") or ():
                assert not _shell_timeout(step.get("run") or ""), (path.name, name)
