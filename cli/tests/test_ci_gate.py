"""CI selection and failure propagation, evaluated from the actual workflow."""

import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts import run_touched_tests
from scripts.ci_test_paths import collected_weights, shard_paths
from scripts.ci_test_plan import plan

ROOT = Path(__file__).resolve().parents[2]


def workflow():
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())


def test_python_shards_cover_every_configured_suite_exactly_once():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    roots = config["tool"]["pytest"]["ini_options"]["testpaths"]
    job = workflow()["jobs"]["python-tests"]
    matrix = plan([], full=True)["matrix"]["include"]
    assert job["strategy"]["matrix"] == "${{ fromJSON(needs.plan.outputs.matrix) }}"
    command = next(
        step["run"] for step in job["steps"] if step.get("name") == "Python tests"
    )
    assert "pytest -c pyproject.toml " in command
    expected = {
        str(path)
        for root in roots
        for pattern in ("test_*.py", "*_test.py")
        for path in Path(root).rglob(pattern)
    }
    selected = []
    for shard in matrix:
        selected.extend(
            shard_paths(
                shard["paths"].split(),
                shard.get("shard", 0),
                shard.get("shard_count", 1),
            )
        )
    assert set(selected) == expected
    assert len(selected) == len(set(selected))


def test_shards_are_balanced_by_test_count_not_by_file_position(tmp_path):
    weights = {"test_a.py": 9, "test_b.py": 1, "test_c.py": 1, "test_d.py": 1}
    for name, count in weights.items():
        body = "".join(f"def test_{i}(): pass\n" for i in range(count))
        (tmp_path / name).write_text(body)

    shards = [shard_paths([str(tmp_path)], index, 2) for index in range(2)]

    loads = [sum(weights[Path(f).name] for f in shard) for shard in shards]
    assert sorted(loads) == [3, 9]
    assert sorted(f for shard in shards for f in shard) == sorted(
        str(tmp_path / name) for name in weights
    )
    assert shards == [shard_paths([str(tmp_path)], index, 2) for index in range(2)]


def test_shard_weights_come_from_pytest_collection_when_given(tmp_path):
    # Static fallback counts nested (class) tests; a collection listing wins over it.
    (tmp_path / "test_class.py").write_text(
        "class TestOne:\n    def test_a(self): pass\n    def test_b(self): pass\n"
    )
    (tmp_path / "test_params.py").write_text("def test_p(): pass\n")
    (tmp_path / "test_plain.py").write_text("def test_x(): pass\ndef test_y(): pass\n")

    static = [shard_paths([str(tmp_path)], index, 2) for index in range(2)]
    assert sorted(len(s) for s in static) == [1, 2]
    assert str(tmp_path / "test_class.py") not in static[1]  # two nested tests

    listing = "".join(f"{tmp_path}/test_params.py::test_p[{i}]\n" for i in range(9))
    listing += f"{tmp_path}/test_plain.py::test_x\n"
    listing += f"{tmp_path}/test_class.py::TestOne::test_a\n"
    listing += "9 deselected in 0.1s\n"
    weights = collected_weights(listing)
    assert weights == {
        f"{tmp_path}/test_params.py": 9,
        f"{tmp_path}/test_plain.py": 1,
        f"{tmp_path}/test_class.py": 1,
    }
    weighted = [
        shard_paths([str(tmp_path)], index, 2, weights=weights) for index in range(2)
    ]
    assert weighted[0] == [str(tmp_path / "test_params.py")]
    assert len(weighted[1]) == 2


def test_the_workflow_takes_the_shard_count_from_the_plan():
    job = workflow()["jobs"]["python-tests"]
    command = next(
        step["run"] for step in job["steps"] if step.get("name") == "Python tests"
    )
    assert "--count '${{ matrix.shard_count }}'" in command
    assert "--collect-only -q" in command
    assert "--collected test-results/collected.txt" in command
    assert command.count('-m "$MARKS"') == 2
    api = [row for row in plan([], full=True)["matrix"]["include"] if "shard" in row]
    assert [row["shard"] for row in api] == list(range(len(api)))
    assert {row["shard_count"] for row in api} == {len(api)}
    assert len(api) == 3


def _workflow_files() -> list[Path]:
    """Every GitHub Actions workflow file, `.yml` or `.yaml` only (no lookalikes)."""
    return sorted(
        path
        for path in (ROOT / ".github/workflows").iterdir()
        if path.suffix in {".yml", ".yaml"}
    )


def _pairs(node: yaml.MappingNode) -> list[tuple[yaml.ScalarNode, yaml.Node]]:
    """A mapping node's scalar keys with their value nodes."""
    return [
        (key, value) for key, value in node.value if isinstance(key, yaml.ScalarNode)
    ]


def _timeout_keys(text: str) -> list[tuple[str, int]]:
    """Every `timeout-minutes` key in the workflow: its job name, or none outside
    `jobs`, and its 1-based line."""
    root = yaml.compose(text)
    keys: list[tuple[str, int]] = []
    if not isinstance(root, yaml.MappingNode):
        return keys
    seen: set[int] = set()

    def walk(node: yaml.Node, job: str, naming_jobs: bool) -> None:
        """Collect the keys under one node, naming jobs from a `jobs` mapping."""
        if id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for key, value in _pairs(node):
                if key.value == "timeout-minutes":
                    keys.append((job, key.start_mark.line + 1))
                walk(value, key.value if naming_jobs else job, key.value == "jobs")
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                walk(item, job, False)

    walk(root, "", False)
    return keys


def _undocumented_caps(text: str) -> list[tuple[str, int]]:
    """The timeout keys without their own dated incident note (Code rule 12), and
    every key on a line shared with another, where no note can sit beside it."""
    lines = text.splitlines()
    keys = _timeout_keys(text)
    shared: dict[int, int] = {}
    for _, number in keys:
        shared[number] = shared.get(number, 0) + 1
    missing: list[tuple[str, int]] = []
    for job, number in keys:
        above: list[str] = []
        for row in reversed(lines[: number - 1]):
            if not row.strip().startswith("#"):
                break
            above.append(row.strip())
        dated = any(re.search(r"20\d\d-\d\d-\d\d", row) for row in above)
        reason = any(
            re.search(r"incident|measured|trial|failure|failed", row, re.I)
            and not re.search(r"no\s+incident|not\s+recorded", row, re.I)
            for row in above
        )
        if shared[number] > 1 or not (dated and reason):
            missing.append((job, number))
    return missing


_SHELL_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!"}
_SHELL_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELLS = {"bash", "dash", "ksh", "sh", "zsh"}
_WRAPPER_OPTIONS = {
    "chrt": {"-p", "-T", "-P", "-D", "-R"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "exec": {"-a"},
    "ionice": {"-c", "-n", "-p", "-t", "-u"},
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
    "time": set(),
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
        "--replace",
    },
}
_WRAPPER_LOOKUPS = {"command": {"v", "V"}}


def _closing(script: str, opener: int, close: str) -> int:
    """The index of the `close` that ends the group opened at `opener`."""
    depth = 1
    quote = ""
    index = opener + 1
    while index < len(script):
        char = script[index]
        if char == "\\":
            index += 2
            continue
        if quote:
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"":
            quote = char
        elif char == script[opener]:
            depth += 1
        elif char == close:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return len(script)


def _heredoc_delimiters(line: str) -> list[tuple[str, bool]]:
    """Each here-document delimiter the line opens, and whether its body expands."""
    delimiters: list[tuple[str, bool]] = []
    quote = ""
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote:
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "#" and (index == 0 or line[index - 1].isspace()):
            break
        if line.startswith("((", index):
            index = _closing(line, index, ")") + 1
            continue
        if line.startswith("<<", index):
            if line.startswith("<<<", index):
                index += 3
                continue
            index += 2
            if index < len(line) and line[index] == "-":
                index += 1
            while index < len(line) and line[index].isspace():
                index += 1
            delimiter: list[str] = []
            expands = True
            while index < len(line) and not line[index].isspace():
                if line[index] in ";&|()<>":
                    break
                if line[index] in "'\"":
                    expands = False
                    closing = line[index]
                    index += 1
                    while index < len(line) and line[index] != closing:
                        delimiter.append(line[index])
                        index += 1
                    index += 1
                    continue
                if line[index] == "\\":
                    index += 1
                    if index < len(line):
                        delimiter.append(line[index])
                        index += 1
                    continue
                delimiter.append(line[index])
                index += 1
            if delimiter:
                delimiters.append(("".join(delimiter), expands))
            continue
        index += 1
    return delimiters


def _without_heredocs(script: str) -> tuple[str, list[str]]:
    """The script without here-document bodies, and the bodies whose expansions run."""
    pending: list[tuple[str, bool]] = []
    body: list[str] = []
    expanding: list[str] = []
    kept: list[str] = []
    for line in script.splitlines(keepends=True):
        if pending:
            if line.strip() != pending[0][0]:
                body.append(line)
                continue
            if pending[0][1]:
                expanding.append("".join(body))
            pending.pop(0)
            body = []
            continue
        kept.append(line)
        pending.extend(_heredoc_delimiters(line))
    return "".join(kept), expanding


def _substituted(text: str) -> list[list[str]]:
    """The commands a text runs through the substitutions it contains."""
    commands: list[list[str]] = []
    index = 0
    while index < len(text):
        if text.startswith("$(", index):
            end = _closing(text, index + 1, ")")
            commands.extend(_commands(text[index + 2 : end]))
            index = end + 1
            continue
        if text[index] == "`":
            end = text.find("`", index + 1)
            end = len(text) if end < 0 else end
            commands.extend(_commands(text[index + 1 : end]))
            index = end + 1
            continue
        index += 1
    return commands


def _commands(script: str) -> list[list[str]]:
    """The words of each command a shell script runs: quoting, comments, line
    continuations, expansions and substitutions read, the operators split."""
    commands: list[list[str]] = [[]]
    substitutions: list[list[str]] = []
    word: list[str] = []
    quote = ""
    tail = ""
    case_depth = 0
    index = 0

    def opens_case() -> bool:
        """Whether `case` is the first real word of the command being built."""
        return all(
            _SHELL_ASSIGNMENT.match(earlier) or earlier in _SHELL_KEYWORDS
            for earlier in commands[-1]
        )

    def end_word() -> None:
        """Add the buffered word to the command being built."""
        nonlocal case_depth, word
        if not word:
            return
        text = "".join(word)
        word = []
        if text == "case" and opens_case():
            case_depth += 1
        elif text == "esac":
            case_depth = max(0, case_depth - 1)
        commands[-1].append(text)

    while index < len(script):
        char = script[index]
        if quote == "'":
            if char == "'":
                quote = ""
            else:
                word.append(char)
                tail = ""
            index += 1
            continue
        if char == "\\":
            if not script.startswith("\\\n", index):
                word.append(script[index + 1 : index + 2])
                tail = ""
            index += 2
            continue
        if char == '"':
            quote = "" if quote else '"'
            tail = ""
            index += 1
            continue
        if char == "'" and not quote:
            quote = "'"
            tail = ""
            index += 1
            continue
        if script.startswith("$(", index):
            end = _closing(script, index + 1, ")")
            substitutions.extend(_commands(script[index + 2 : end]))
            index = end + 1
            continue
        if script.startswith("${", index):
            end = _closing(script, index + 1, "}")
            word.append(script[index : end + 1])
            substitutions.extend(_substituted(script[index + 2 : end]))
            tail = ""
            index = end + 1
            continue
        if char == "`":
            end = script.find("`", index + 1)
            end = len(script) if end < 0 else end
            substitutions.extend(_commands(script[index + 1 : end]))
            index = end + 1
            continue
        if not quote:
            if char == "#" and not word:
                newline = script.find("\n", index)
                index = len(script) if newline < 0 else newline
                continue
            if char == "|" and case_depth and not commands[-1]:
                word = []
                index += 1
                continue
            if char == ")":
                if case_depth and not commands[-1]:
                    word = []
                    index += 1
                    continue
                end_word()
                if commands[-1]:
                    commands.append([])
                tail = ""
                index += 1
                continue
            if char in "({}" and not word:
                after = script[index + 1] if index + 1 < len(script) else " "
                if char != "(" and after not in " \t\n;&|)":
                    word.append(char)
                    tail = char
                    index += 1
                    continue
                if commands[-1]:
                    commands.append([])
                tail = ""
                index += 1
                continue
            if char == "&" and (tail in {"<", ">"} or script.startswith("&>", index)):
                word.append(char)
                tail = "&"
                index += 1
                continue
            if char.isspace() or char in ";&|":
                end_word()
                if (char in ";&|" or char == "\n") and commands[-1]:
                    commands.append([])
                tail = ""
                index += 1
                continue
        word.append(char)
        tail = char if not quote else ""
        index += 1
    end_word()
    return [command for command in commands + substitutions if command]


def _skip_options(words: list[str], index: int, values: set[str]) -> int:
    """The index of the first word after the options that start at `index`."""
    while index < len(words) and words[index].startswith("-") and words[index] != "-":
        index += 2 if words[index] in values else 1
    return index


def _timeout_command(commands: list[list[str]]) -> bool:
    """Whether a command's first real word runs `timeout`."""
    for words in commands:
        index = 0
        while index < len(words):
            word = words[index]
            if _SHELL_ASSIGNMENT.match(word) or word in _SHELL_KEYWORDS:
                index += 1
                continue
            if word == "for":
                index += 2
                continue
            if word in _WRAPPER_LOOKUPS:
                end = _skip_options(words, index + 1, set())
                if any(
                    option.startswith("-")
                    and not option.startswith("--")
                    and set(option[1:]) & _WRAPPER_LOOKUPS[word]
                    for option in words[index + 1 : end]
                ):
                    break
                index = end
                continue
            if word in _WRAPPER_OPTIONS:
                index = _skip_options(words, index + 1, _WRAPPER_OPTIONS[word])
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
                index += 2
                continue
            if word in _SHELLS:
                end = _skip_options(words, index + 1, set())
                if (
                    "-c" in words[index + 1 : end]
                    and end < len(words)
                    and _timeout_command(_commands(words[end]))
                ):
                    return True
                index = end + 1
                continue
            if word == "eval":
                if _timeout_command(_commands(" ".join(words[index + 1 :]))):
                    return True
                index = len(words)
                continue
            if word == "timeout":
                return True
            break
    return False


def _shell_timeout(run: str) -> bool:
    """A command position whose first word is `timeout`, wherever the shell runs it."""
    script, expanding = _without_heredocs(run)
    commands = _commands(script)
    for body in expanding:
        commands.extend(_substituted(body))
    return _timeout_command(commands)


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
        "echo start && timeout 5m pytest",
        "echo ready & timeout 5m pytest",
        "echo ready |& timeout 5m pytest",
        "env timeout 5m pytest",
        "FOO=1 BAR=2 timeout 5m pytest",
        'echo "$(sleep 1 && timeout 5m pytest)"',
        "while true; do timeout 5m pytest; done",
        "sudo -u root timeout 5m pytest",
        "(timeout 5m pytest)",
        '"timeout" 5m pytest',
        "# Don't let it hang\ntimeout 5m pytest\n# Don't hide the status",
        'echo "# Build"; timeout 5m pytest',
        'echo "Don\'t hang"\ntimeout 5m pytest',
        "time -p timeout 5m pytest",
        "xargs -n 1 timeout 5m pytest",
        'echo "${RESULT:-$(timeout 5m pytest)}"',
        "echo 'ready >'& timeout 5m pytest",
        "cat <<'EOF'\nDon't hang\nEOF\ntimeout 5m pytest",
        "nice -n 10 timeout 5m pytest",
        "stdbuf -oL timeout 5m pytest",
        "setsid timeout 5m pytest",
        "bash -c 'timeout 5m pytest'",
        "eval 'timeout 5m pytest'",
        "uv run timeout 5m pytest",
        "# write via <<EOF\ntimeout 5m pytest",
        "(( x = 1 << 2 ))\ntimeout 5m pytest",
        "cat <<EOF\n$(timeout 5m x)\nEOF",
        "env --chdir /tmp timeout 5m x",
        "sudo --user root timeout 5m x",
    ]
    for run in detected:
        assert _shell_timeout(run), run
    ignored = [
        "echo 'timeout 5m pytest'",
        "echo 'example; timeout 5m pytest'",
        'echo "example; timeout 5m pytest"',
        'echo "a quoted \\"timeout\\" word"',
        'echo "done) timeout" cd',
        "# timeout 5m pytest",
        "# 2026-11-24 incident: timeout 5m pytest",
        "echo hello \\\n  timeout 5m pytest",
        "echo '$(timeout 5m pytest)'",
        "echo ${timeout}",
        "echo ${MODE:-local} timeout",
        "echo ok >& timeout",
        "command -v timeout",
        "command -p -v timeout",
        "xargs -I timeout echo timeout",
        'case "$status" in\n  timeout) echo "timed out" ;;\nesac',
        "cat <<EOF\ntimeout 5m pytest\nEOF\necho ok",
        'case "$s" in\n timeout|foo) echo hi ;;\nesac',
        "echo file{1,2} timeout x",
        "command -pv timeout",
        "echo timeout-minutes",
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


def test_every_workflow_timeout_has_a_dated_incident():
    """Code rule 12: a job or step timeout needs a dated comment beside it; the
    per-test `--timeout=60` bounds a stuck Python test only, never a legitimate run."""
    for path in _workflow_files():
        undocumented = _undocumented_caps(path.read_text())
        assert not undocumented, (path.name, undocumented)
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
    assert "--timeout=60" in step["run"]
    for path in _workflow_files():
        for name, job in yaml.safe_load(path.read_text())["jobs"].items():
            for step in job.get("steps") or ():
                assert not _shell_timeout(step.get("run") or ""), (path.name, name)


def test_python_type_gate_covers_every_workspace_source_root():
    """mypy reads every uv workspace member's `src`, and none of the TypeScript ones."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    configured = set(config["tool"]["mypy"]["mypy_path"])
    members = config["tool"]["uv"]["workspace"]
    workspace = {
        str(source.relative_to(ROOT))
        for pattern in members["members"]
        for member in ROOT.glob(pattern)
        if (member / "pyproject.toml").is_file()
        and str(member.relative_to(ROOT)) not in members["exclude"]
        for source in [member / "src"]
        if source.is_dir()
    }
    assert "cli/src" in workspace and "services/zero/src" not in workspace
    assert configured == workspace

    recipe = (ROOT / "Makefile").read_text().partition("type-py:\n")[2]
    recipe = recipe.partition("\n\n")[0]
    assert configured <= set(recipe.split())


def test_dispatch_vitest_links_zeros_packages_after_installing_webs():
    """The web suite imports Zero's sources, whose packages link to web's once those
    are installed and before Vitest runs."""
    steps = [step.get("run", "") for step in workflow()["jobs"]["web-tests"]["steps"]]
    install = steps.index("cd web && pnpm install --frozen-lockfile")
    link = steps.index("make services/zero/node_modules")
    vitest = next(index for index, run in enumerate(steps) if "vitest run" in run)
    assert install < link < vitest


def test_dispatch_tools_provisions_parser_runtime_before_cli_tests():
    """The tools matrix has the pinned runtime for the parser's own setup."""
    jobs = workflow()["jobs"]
    tools = next(
        row
        for row in plan([], full=True)["matrix"]["include"]
        if row["surface"] == "tools"
    )
    assert "cli" in tools["paths"].split()
    python_steps = jobs["python-tests"]["steps"]
    web_steps = jobs["web-tests"]["steps"]
    for action in ("pnpm/action-setup@", "actions/setup-node@"):
        reference = next(
            step for step in web_steps if step.get("uses", "").startswith(action)
        )
        actual = next(
            step for step in python_steps if step.get("uses", "").startswith(action)
        )
        assert actual["uses"] == reference["uses"]
        assert actual["if"] == "matrix.surface == 'tools'"
        assert python_steps.index(actual) < next(
            index
            for index, step in enumerate(python_steps)
            if step.get("name") == "Python tests"
        )
        if action.startswith("pnpm/"):
            assert actual["with"] == reference["with"]
        else:
            assert actual["with"]["node-version-file"] == ".nvmrc"
            assert actual["with"]["cache"] == "pnpm"
            assert (
                actual["with"]["cache-dependency-path"]
                == "scripts/polling_guard/parser/pnpm-lock.yaml"
            )


@pytest.mark.parametrize(
    ("python_selected", "web_selected", "python_result", "web_result", "passed"),
    [
        ("true", "true", "success", "success", True),
        ("true", "false", "success", "skipped", True),
        ("false", "true", "skipped", "success", True),
        ("false", "false", "skipped", "skipped", True),
        ("true", "true", "skipped", "success", False),
        ("true", "true", "success", "skipped", False),
        ("true", "true", "failure", "success", False),
        ("true", "true", "success", "cancelled", False),
        ("false", "false", "success", "skipped", False),
        ("false", "false", "skipped", "failure", False),
        ("", "false", "skipped", "skipped", False),
    ],
)
def test_aggregate_accepts_only_expected_outcomes(
    python_selected, web_selected, python_result, web_result, passed
):
    gate = workflow()["jobs"]["full-tests"]
    assert gate["if"] == "always() && github.event_name == 'workflow_dispatch'"
    assert set(gate["needs"]) == {"plan", "lint", "python-tests", "web-tests"}
    result = run_aggregate(
        PYTHON_SELECTED=python_selected,
        WEB_SELECTED=web_selected,
        PYTHON_RESULT=python_result,
        WEB_RESULT=web_result,
    )
    assert (result.returncode == 0) == passed


def test_tests_run_only_on_dispatch_and_main_pushes_mark_the_merge() -> None:
    """Tests are paused to save Actions minutes; a push to main still concludes
    CI with success, which build-images.yml chains on, and migrate-database.yml
    follows Build images."""
    config = workflow()
    triggers = config.get("on", config.get(True))
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]}
    jobs = config["jobs"]
    assert jobs["plan"]["if"] == "github.event_name == 'workflow_dispatch'"
    assert jobs["python-tests"]["needs"] == "plan"
    assert jobs["merged"]["if"] == "github.event_name == 'push'"
    assert "needs" not in jobs["merged"]
    build = yaml.safe_load((ROOT / ".github/workflows/build-images.yml").read_text())
    assert build.get("on", build.get(True))["workflow_run"]["workflows"] == ["CI"]
    migrate = yaml.safe_load(
        (ROOT / ".github/workflows/migrate-database.yml").read_text()
    )
    assert migrate.get("on", migrate.get(True))["workflow_run"]["workflows"] == [
        "Build images"
    ]


def test_contracts_run_the_okf_checks_the_paused_lint_job_ran() -> None:
    """With Actions tests paused, `make contracts` in the pre-push gate is where
    OKF validation and the impact policy still run."""
    recipe = "\n".join(_contracts_recipe())

    assert (
        "ge-okf validate okf/ --profile ge-graph --strict --external-root .notes"
        in recipe
    )
    assert (
        "ge-okf impact okf/ --policy okf/coverage-policy.json --base origin/main"
        in recipe
    )


def run_aggregate(**overrides):
    step = workflow()["jobs"]["full-tests"]["steps"][0]
    values = (
        dict(
            PLAN_RESULT="success",
            LINT_RESULT="success",
            PYTHON_SELECTED="false",
            WEB_SELECTED="false",
            PYTHON_RESULT="skipped",
            WEB_RESULT="skipped",
        )
        | overrides
    )
    assert set(step["env"]) == set(values)
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        env={**os.environ, **values},
        check=False,
        timeout=5,
    )


@pytest.mark.parametrize("dependency", ["PLAN_RESULT", "LINT_RESULT"])
def test_aggregate_rejects_failed_prerequisite(dependency):
    assert run_aggregate(**{dependency: "failure"}).returncode != 0


@pytest.mark.parametrize(
    ("paths", "surfaces", "web"),
    # This file names these paths as data, so its `tools` shard reads them; `core`'s
    # storage guard reads API and worker sources; the map adds the tests aimed at them.
    [
        (
            ["services/api/src/ge_api/main.py"],
            {"api-1", "api-2", "api-3", "core", "tools"},
            False,
        ),
        (
            ["services/gateway-runtime/src/ge_gateway_runtime/main.py"],
            {"api-1", "api-2", "api-3", "gateway-runtime", "tools"},
            False,
        ),
        (
            ["services/worker/src/ge_worker/service.py"],
            {"api-1", "api-2", "api-3", "core", "tools", "worker"},
            False,
        ),
        (["packages/ge-core/tests/test_deleted.py"], {"core"}, False),
        (
            ["packages/ge-cloud-run-identity/src/ge_cloud_run_identity/token.py"],
            {"api-1", "api-2", "api-3", "tools"},
            False,
        ),
        (["web/src/components/example.tsx"], {"tools"}, True),
        (
            ["services/api/src/ge_api/main.py", "web/src/example.test.ts"],
            {"api-1", "api-2", "api-3", "core", "tools"},
            True,
        ),
        (["cli/src/ge_cli/main.py"], {"api-1", "api-2", "api-3", "tools"}, False),
        # A doc's code blocks are read by the temp-folder guard in cli/tests.
        (["README.md"], {"tools"}, False),
        ([".gitignore"], set(), False),
    ],
)
def test_pr_selects_only_owned_surfaces(paths, surfaces, web):
    selected = plan(paths)
    assert {row["surface"] for row in selected["matrix"]["include"]} == surfaces
    assert selected["web"] == web
    assert selected["python"] == bool(surfaces)
    assert ("lint-web" in selected["lint_targets"]) == web
    if paths == ["cli/src/ge_cli/main.py"]:
        # ge-okf's CLI tests import ge_cli, so they run beside the CLI suite.
        rows = selected["matrix"]["include"]
        tools = next(row for row in rows if row["surface"] == "tools")["paths"]
        assert tools == "packages/ge-okf cli"


def test_shared_python_configuration_selects_its_readers_but_not_web():
    """As the pre-push gate does, a shared input runs the suites of the tests naming it,
    not every suite and not web."""
    selected = plan(["pyproject.toml"])
    readers = run_touched_tests._suites_naming("pyproject.toml")
    assert "cli/tests/test_ci_gate.py" in readers
    assert selected["matrix"] == plan(readers)["matrix"]
    assert selected["mode"] == "touched PR surfaces"
    assert not selected["web"]


def test_unknown_source_fails_over_to_full_coverage():
    selected = plan(["unmapped/launch.sh"])
    assert selected["matrix"] == plan([], full=True)["matrix"]
    assert selected["web"]
    assert selected["unmapped"] == ["unmapped/launch.sh"]


def test_ci_planner_uses_all_pr_commits_and_both_rename_sides(tmp_path, monkeypatch):
    import json

    from scripts.ci_test_plan import main

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci-test@example.invalid")
    old = tmp_path / "services/api/tests/test_move.py"
    old.parent.mkdir(parents=True)
    old.write_text("def test_example(): pass\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    new = tmp_path / "services/worker/tests/test_move.py"
    new.parent.mkdir(parents=True)
    git("mv", str(old), str(new))
    git("commit", "-qm", "move between surfaces")
    (tmp_path / ".gitattributes").write_text("# later metadata-only commit\n")
    git("add", ".")
    git("commit", "-qm", "later commit")
    head = git("rev-parse", "HEAD")
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"pull_request": {"base": {"sha": base}, "head": {"sha": head}}})
    )
    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    main()
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    rows = json.loads(values["matrix"])["include"]
    assert {row["surface"] for row in rows} == {"api-1", "api-2", "api-3", "worker"}
    assert values["web"] == "false"

    for event_name in ("push", "workflow_dispatch"):
        monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
        main()
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert json.loads(values["matrix"]) == plan([], full=True)["matrix"]
        assert values["web"] == "true"

    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    event.write_text(
        json.dumps({"pull_request": {"base": {"sha": "a" * 40}, "head": {"sha": head}}})
    )
    output.unlink()
    with pytest.raises(subprocess.CalledProcessError):
        main()
    assert not output.exists()


def test_contracts_run_the_temp_folder_guard_on_every_push() -> None:
    """`contracts` is the one target every push runs, a push of OKF notes alone
    included, so the guard that reads those notes' commands runs there."""
    recipe = re.sub(r"\\\n[ \t]*", "", "\n".join(_contracts_recipe()))
    guard = "cli/tests/test_temp_folder_guard.py"
    line = next(line for line in recipe.splitlines() if guard in line)
    # A tree whose own Makefile names the guard must have it: a deleted file fails.
    assert line.strip().startswith("! grep -q test_temp_folder_guard.py Makefile || ")
    assert all(
        f"test ! -f {quote}{guard}{quote}" not in line for quote in ("", "'", '"')
    )
    # Run by hand, `contracts` has no gate temp folder: pytest's capture files need one.
    scratch = '"$$HOME/.cache/ge-gate-tmp/contracts"'
    assert f"mkdir -p {scratch} && TMPDIR={scratch} uv run python " in line
    assert f'scripts/lanes/bounded_suite.py" gate --suite-lock {guard}' in line


def test_contracts_run_the_terraform_tests_the_paused_lint_job_ran() -> None:
    recipe = "\n".join(_contracts_recipe())

    assert "$(TF_RUN) -chdir=infra/litellm/gcp init -backend=false -input=false" in (
        recipe
    )
    assert "$(TF_RUN) -chdir=infra/litellm/gcp test -no-color" in recipe


def test_contracts_terraform_is_the_mise_pin_unless_ci_overrides_it() -> None:
    """The gate runs mise.lock's Terraform, never PATH's; CI's runner has no mise, so
    its lint job installs the same pin and overrides the variable."""
    makefile = (ROOT / "Makefile").read_text()
    lint = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"][
        "lint"
    ]

    assert (
        'TERRAFORM ?= MISE_TRUSTED_CONFIG_PATHS="$(CURDIR)" mise exec -- terraform'
        in makefile
    )
    assert lint["env"]["TERRAFORM"] == "terraform"


def test_contracts_terraform_survives_a_checkout_path_with_a_space(
    tmp_path: Path,
) -> None:
    """Make pastes $(CURDIR) into the shell, so the trusted path must stay one word."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "mise"
    fake.write_text('#!/bin/sh\necho "trust=$MISE_TRUSTED_CONFIG_PATHS args=$*"\n')
    fake.chmod(0o755)
    checkout = tmp_path / "my checkout"
    checkout.mkdir()
    probe = tmp_path / "probe.mk"
    probe.write_text(f"include {ROOT / 'Makefile'}\nprobe:\n\t$(TERRAFORM) version\n")

    result = subprocess.run(
        ["make", "-s", "-f", str(probe), "-C", str(checkout), "probe"],
        capture_output=True,
        text=True,
        env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"trust={checkout} args=exec -- terraform version"


def _contracts_recipe() -> list[str]:
    """Collect the complete contract recipes from the aggregate's prerequisites."""
    text = (ROOT / "Makefile").read_text()
    targets = text.partition("contracts: ")[2].splitlines()[0].split()
    return [
        line.strip()
        for target in targets
        for line in text.partition(target + ":\n")[2].partition("\n\n")[0].splitlines()
    ]


def test_contracts_run_the_okf_freshness_comparison_the_paused_lint_job_ran() -> None:
    assert (
        "uv run ge-okf freshness okf/ --no-strict --external-root .notes "
        "--base origin/main" in _contracts_recipe()
    )


def test_shared_contracts_skip_terraform_on_a_tree_without_the_module(
    tmp_path: Path,
) -> None:
    """The shared hook runs this recipe against older pushed trees, which may
    predate infra/litellm/gcp; Terraform exits 1 on a missing -chdir."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "terraform"
    fake.write_text('#!/bin/sh\ntest -d "${1#-chdir=}"\n')
    fake.chmod(0o755)
    tree = tmp_path / "tree"
    tree.mkdir()
    # `make TERRAFORM=terraform` is how the CI lint job runs these same lines.
    lines = [
        line.replace("$(TF_RUN)", "terraform")
        for line in _contracts_recipe()
        if "$(TF_RUN)" in line
    ]

    assert len(lines) == 2
    for line in lines:
        result = subprocess.run(
            ["sh", "-c", line],
            cwd=tree,
            env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"},
        )
        assert result.returncode == 0, line
