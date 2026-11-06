"""Keep shell loop detection independent of other inventory domains."""

import json
import subprocess
import sys
from collections import Counter

import pytest

from scripts import polling_policy as policy
from scripts.polling_guard.common import Site
from scripts.polling_guard.shell import (
    docker_shell_sites,
    javascript_template_shell_sites,
    scan_shell,
    shell_sites,
)


@pytest.mark.parametrize(
    "source",
    ["for ((;;)); do sleep 1; done", "for ((i=0;i<3;i++)); do\n sleep 1\ndone"],
)
def test_c_style_shell_loops(source):
    """Semicolons inside a Bash loop header do not hide the delayed loop."""
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


@pytest.mark.parametrize(
    "source",
    [
        "while true; do echo '# waiting'; sleep 1; done",
        'while true; do echo "# waiting"; sleep 1; done # comment',
    ],
)
def test_quoted_shell_hashes_do_not_hide_waits(source):
    """A quoted hash does not start a shell comment or swallow later commands."""
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


@pytest.mark.parametrize(
    "source,count",
    [
        ('while true; do echo "done"; read_state; sleep 5; done', 1),
        ('while true; do echo "sleep 5 done"; sleep 5; sleep 10; done', 2),
        ('echo "while true; do sleep 5; done"', 0),
        ('while true; do sleep "5"; done', 1),
        ('while true; do echo "done\nstill data"; sleep 5; done', 1),
        ('echo "while true; do\nsleep 5; done"', 0),
        ('echo "$(while true; do sleep "5"; done)"', 1),
        ('echo "$(echo "$(while true; do sleep 5; done)")"', 1),
        ('echo "$(echo "done"; while true; do sleep 5; done)"', 1),
        ("echo '$(while true; do sleep 5; done)'", 0),
        (r'while true; do echo "say \"done\""; sleep 5; done', 1),
    ],
)
def test_shell_loop_keywords_inside_quoted_data_are_ignored(source, count):
    """Ignore shell syntax in quoted arguments while counting real delayed loops."""
    assert sum(shell_sites("infra/example.sh", source).values()) == count


@pytest.mark.parametrize(
    "source,count",
    [
        ("until ready; do sleep 1; done", 1),
        ("for item in items; do sleep 1; done", 1),
        ("while test -n ${value#prefix}; do\n sleep 1\ndone", 1),
        ("while :; do echo done; sleep 1; done", 1),
        ("while :; do echo sleep; done", 0),
        (r"while :; do \bsleep\b; done", 0),
    ],
)
def test_shell_commands_and_parameter_hashes(source, count):
    """Only command-position keywords alter loops; parameter hashes remain data."""
    assert sum(shell_sites("scripts/example.sh", source).values()) == count


@pytest.mark.parametrize("delimiter", ["EOF", "'EOF'", '"EOF"'])
def test_heredoc_data_does_not_create_shell_candidates(delimiter):
    """Here-document text is data, with executable shell after it still scanned."""
    source = (
        f"cat <<{delimiter}\nwhile :; do sleep 1; done\n"
        "EOF\nwhile :; do sleep 2; done\n"
    )
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


def test_unquoted_heredoc_command_substitution_remains_executable():
    """Unquoted heredocs expand command substitutions; quoted heredocs do not."""
    source = "cat <<EOF\n$(while :; do sleep 1; done)\nEOF\n"
    assert sum(shell_sites("infra/example.sh", source).values()) == 1
    assert not shell_sites("infra/example.sh", source.replace("<<EOF", "<<'EOF'"))


@pytest.mark.parametrize(
    "launcher,count",
    [
        ("bash -e", 1),
        ("  sh -eu", 1),
        ("echo ok;   bash -x -s --", 1),
        ("cat", 0),
        ("bash script.sh", 0),
        ("bash 'script.sh'", 0),
        ("bash -c 'echo ok'", 0),
        ("bash -n", 0),
    ],
)
def test_shell_stdin_heredoc_with_literal_options(launcher, count):
    """Only a literal shell reading stdin executes the heredoc as a script."""
    source = f"{launcher} <<'EOF'\nwhile :; do sleep 1; done\nEOF\n"
    assert sum(shell_sites("infra/example.sh", source).values()) == count


@pytest.mark.parametrize(
    "source,count",
    [
        ("while :; do if sleep 1; then probe; fi; done", 1),
        ("while :; do if probe; then :; elif sleep 1; then :; fi; done", 1),
        ("if sleep 1; then probe; fi", 0),
        ("if probe; then :; elif sleep 1; then :; fi", 0),
        ("while :; do echo if sleep 1; done", 0),
        ("while :; do :; done; if sleep 1; then :; fi", 0),
    ],
)
def test_conditional_commands_inside_shell_loops(source, count):
    """Condition starters expose commands without treating arguments as commands."""
    assert sum(shell_sites("infra/example.sh", source).values()) == count


def test_multiple_tab_stripped_heredocs_keep_only_expansions():
    """Process each delimiter in order and keep multiline command substitutions."""
    source = (
        "cat <<-'ONE' <<TWO\n\twhile :; do sleep 1; done\n\tONE\n"
        "$(while :; do\n sleep 2; done)\nTWO\n"
    )
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


def test_quoted_heredoc_operator_is_data():
    """A redirection-looking string cannot consume later executable shell."""
    source = 'echo "<<EOF"\nwhile :; do sleep 1; done\n'
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


@pytest.mark.parametrize(
    "instruction,count",
    [
        ("RUN while :; do sleep 1; done <<EOF", 1),
        ("RUN while :; do sleep 1; done; cat <<EOF", 1),
        ("RUN cat <<EOF", 0),
        ("RUN <<EOF", 1),
    ],
)
def test_docker_heredoc_prefix_keeps_instruction_loop_scope(instruction, count):
    """A RUN prefix is Docker syntax; only its executable shell keeps loop scope."""
    source = instruction + "\nwhile :; do sleep 2; done\nEOF\n"
    assert sum(docker_shell_sites("images/demo/Dockerfile", source).values()) == count


def test_unsupported_heredoc_delimiter_does_not_swallow_later_commands():
    """A partially matched delimiter cannot hide the rest of the file."""
    source = "cat <<EOF$SUFFIX\ntext\nEOF$SUFFIX\nwhile :; do sleep 1; done\n"
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


def test_shell_function_body_has_independent_loop_scope():
    """A deferred function does not inherit its definition's enclosing loop."""
    source = "while read x; do later() { sleep 1; }; done"
    assert not shell_sites("infra/example.sh", source)
    source = "while read x; do later() { while true; do sleep 1; done; }; done"
    assert shell_sites("infra/example.sh", source) == Counter(
        {Site("infra/example.sh", "<shell>.later", "shell-loop-sleep"): 1}
    )


def test_shell_loop_after_one_line_function_has_outer_owner():
    """A closed one-line function does not own a following loop."""
    source = "mark() { stat file; }\nwhile changed; do sleep 1; done\n"
    assert shell_sites("infra/example.sh", source) == Counter(
        {Site("infra/example.sh", "<shell>", "shell-loop-sleep"): 1}
    )


@pytest.mark.parametrize("wrapper", ["command", "env", "time"])
def test_shell_execution_wrappers_keep_waits_visible(wrapper):
    """Shell command wrappers do not conceal a delayed loop command."""
    assert (
        sum(
            shell_sites(
                "infra/example.sh", f"while true; do {wrapper} sleep 1; done"
            ).values()
        )
        == 1
    )
    assert not shell_sites("infra/example.sh", f"echo {wrapper} sleep 1")


@pytest.mark.parametrize("option", ["-v", "-V"])
def test_shell_command_lookup_does_not_wait(option):
    """Command lookup describes sleep without executing it."""
    source = f"while read item; do command {option} sleep; done"
    assert not shell_sites("infra/example.sh", source)


def test_shell_environment_assignments_keep_wrapped_waits_visible():
    """Environment options and assignments can precede the real command."""
    assert (
        sum(
            shell_sites(
                "infra/example.sh", "while true; do env -i RATE=1 sleep 1; done"
            ).values()
        )
        == 1
    )


@pytest.mark.parametrize(
    "source,count",
    [
        ("while true; do /usr/bin/sleep 1; done\n", 1),
        ("while /bin/sleep 1; do read_state; done\n", 1),
        ("while true; do echo /usr/bin/sleep; done\n", 0),
    ],
)
def test_path_qualified_shell_sleep_at_command_position(source, count):
    """Literal paths identify sleep only where a command executes."""
    assert sum(shell_sites("infra/check.sh", source).values()) == count


@pytest.mark.parametrize(
    "source,count",
    [
        ("while true; do echo $((1 + 2)); sleep 1; done", 1),
        ("echo $((1 + $(while true; do sleep 1; done)))", 1),
        ("echo $((1 + 2))", 0),
    ],
)
def test_shell_arithmetic_preserves_command_substitution(source, count):
    """Mask arithmetic while retaining commands evaluated inside it."""
    assert sum(shell_sites("infra/example.sh", source).values()) == count


@pytest.mark.parametrize(
    "instruction",
    [
        "RUN while ready; do \\\n    sleep 2; done\n",
        "CMD while ready; do sleep 2; done\n",
        "ENTRYPOINT while ready; do sleep 2; done\n",
    ],
)
def test_shell_form_docker_instructions_count_waits(instruction):
    """Count waits in shell-form instructions, including line continuations."""
    path = "images/tool.Dockerfile"
    assert docker_shell_sites(path, instruction) == Counter(
        {Site(path, "<shell>", "shell-loop-sleep"): 1}
    )


@pytest.mark.parametrize(
    "source",
    [
        'RUN ["sh", "-c", "while ready; do sleep 2; done"]\n',
        "# RUN while ready; do sleep 2; done\n",
        'ENV NOTE="while ready; do sleep 2; done"\n',
        'RUN echo "while ready; do sleep 2; done"\n',
    ],
)
def test_docker_exec_form_and_data_are_not_shell_form(source):
    """Leave exec-form and quoted examples outside shell-form detection."""
    assert not docker_shell_sites("images/tool.Dockerfile", source)


def test_embedded_shell_keeps_the_callers_site_identity():
    """Keep the source path and enclosing owner supplied by a later composer."""
    path = "services/api/src/example.py"
    source = "recheck() { while ready; do sleep 2; done; }"
    assert shell_sites(path, source, "worker.build") == Counter(
        {Site(path, "worker.build.recheck", "shell-loop-sleep"): 1}
    )


def test_masked_javascript_template_keeps_its_embedded_shell_owner():
    """Count shell in retained template text under the monolith's owner."""
    path = "scripts/example.ts"
    masked = "          `while ready; do sleep 2; done`       "
    assert javascript_template_shell_sites(path, masked) == Counter(
        {Site(path, "<embedded-shell>", "shell-loop-sleep"): 1}
    )


def test_shell_language_composes_embedded_literals_without_timer_duplicates(tmp_path):
    """Shell selection keeps Python owners and JS templates without unrelated timers."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "job.py").write_text(
        'def launch():\n script="while :; do read; sleep 1; done"\n'
    )
    (scripts / "job.ts").write_text(
        "exec(`while :; do read; sleep 1; done`); setInterval(read, 1);"
    )
    (scripts / "job.sh").write_text("while :; do read; sleep 1; done")
    (scripts / "job.toml").write_text(
        '[tasks.job]\nrun="while :; do read; sleep 1; done"'
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    actual = policy.inventory(tmp_path, language="shell")
    assert actual == Counter(
        {
            Site("scripts/job.py", "launch", "shell-loop-sleep"): 1,
            Site("scripts/job.ts", "<embedded-shell>", "shell-loop-sleep"): 1,
            Site("scripts/job.sh", "<shell>", "shell-loop-sleep"): 1,
        }
    )
    assert policy.inventory(tmp_path, language="javascript") == Counter(
        {Site("scripts/job.ts", "<module>", "interval"): 1}
    )
    assert not policy.inventory(tmp_path, language="python")


def test_shell_inventory_composes_python_fstring_fragments(tmp_path):
    """Scan the command shape across interpolations under its Python owner."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "job.py").write_text(
        "def launch(port):\n"
        '    command = ("while :; do " f"probe {port} && exit 0; " "sleep 1; done")\n'
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    assert policy.inventory(tmp_path, language="shell") == Counter(
        {Site("scripts/job.py", "launch", "shell-loop-sleep"): 1}
    )


def test_shell_ledger_keeps_embedded_python_separate(tmp_path):
    """Embedded shell allowances belong to shell even when stored in Python files."""
    row = dict(
        path="scripts/job.py",
        symbol="launch",
        kind="shell-loop-sleep",
        count=1,
        category="outstanding",
        reason="Existing shell wait awaits conversion.",
    )
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"version": 1, "sites": [row]}))
    assert policy.read_policy(ledger, language="shell") == {
        Site(row["path"], row["symbol"], row["kind"]): 1
    }
    assert not policy.read_policy(ledger, language="python")


def test_shell_inventory_matches_reviewed_rows():
    """The checked Shell scope matches every reviewed count in the ledger."""
    assert not policy.violations(
        policy.inventory(policy.ROOT, language="shell"),
        policy.read_policy(policy.POLICY, language="shell"),
    )


def test_shell_check_cli_matches_reviewed_rows():
    """The direct Shell check accepts the indexed, reviewed inventory."""
    result = subprocess.run(
        [
            sys.executable,
            str(policy.ROOT / "scripts/polling_policy.py"),
            "--language",
            "shell",
        ],
        cwd=policy.ROOT.parent,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "shell inventory:" in result.stdout


def test_shell_cli_prints_only_shell_rows_without_mutating_ledger():
    """The Shell CLI leaves deployment configuration outside its scope."""
    before = policy.POLICY.read_bytes()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(policy.ROOT / "scripts/polling_policy.py"),
            "--language",
            "shell",
            "--inventory",
        ],
        cwd=policy.ROOT.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    rows = json.loads(result.stdout)
    assert rows and all(row["kind"] == "shell-loop-sleep" for row in rows)
    assert before == policy.POLICY.read_bytes()


def test_heredoc_operator_in_multiline_quoted_text_does_not_hide_loop():
    """Quoted redirection-like text must not consume following shell commands."""
    source = 'printf "%s\\n" "help\n<<EOF\n"\nwhile :; do sleep 1; done\n'
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


def test_docker_run_heredoc_executes_its_body():
    """Docker RUN heredoc body is shell code, unlike data passed to cat."""
    source = "FROM base\nRUN <<EOF\nwhile :; do sleep 1; done\nEOF\n"
    assert sum(docker_shell_sites("images/example.Dockerfile", source).values()) == 1


def test_docker_run_shell_options_execute_stdin_heredoc():
    """Docker shell-form prefixes retain literal shell stdin execution."""
    source = "FROM base\nRUN bash -e <<'EOF'\nwhile :; do sleep 1; done\nEOF\n"
    assert sum(docker_shell_sites("images/example.Dockerfile", source).values()) == 1


def test_javascript_help_string_is_not_a_template():
    """Backticks inside a quoted help string are not template literals."""
    source = 'const help = "`while :; do sleep 1; done`";'
    assert not scan_shell("scripts/example.js", source)


def test_loop_do_on_next_line_and_sleep_in_condition():
    """A next-line do preserves the repeated loop condition and body."""
    source = "while sleep 1\ndo\n echo ok\ndone\n"
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


def test_shell_inventory_routes_supported_source_types(tmp_path):
    """Inventory routes real indexed Docker, Astro, and extensionless hook files."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name, content in {
        "images/Dockerfile": "FROM base\nRUN <<EOF\nwhile :; do sleep 1; done\nEOF\n",
        "web/page.astro": (
            "<p>`while :; do sleep 1; done`</p>\n"
            "<script>const cmd = `while :; do sleep 1; done`;</script>"
        ),
        ".githooks/pre-push": "#!/bin/sh\nwhile :; do sleep 1; done\n",
        "scripts/encoded.py": (
            '# coding: latin-1\n# café\ncommand = "while :; do sleep 1; done"\n'
        ),
    }.items():
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode("latin-1" if name.endswith(".py") else "utf-8"))
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    assert policy.inventory(tmp_path, language="shell") == Counter(
        {
            Site("images/Dockerfile", "<shell>", "shell-loop-sleep"): 1,
            Site("web/page.astro", "<embedded-shell>", "shell-loop-sleep"): 1,
            Site(".githooks/pre-push", "<shell>", "shell-loop-sleep"): 1,
            Site("scripts/encoded.py", "<module>", "shell-loop-sleep"): 1,
        }
    )


def test_next_line_do_body_was_already_scanned():
    """A standalone do opens loop scope for the following body."""
    source = "while ready\ndo\n sleep 1\ndone\n"
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


def test_yaml_outside_quote_does_not_hide_command_block():
    """Apostrophes in YAML metadata cannot quote the next shell command."""
    source = (
        "name: A runner's test\nsteps:\n  - run: |\n      while :; do sleep 1; done\n"
    )
    assert sum(shell_sites(".github/workflows/example.yml", source).values()) == 1


def test_docker_heredoc_data_is_not_a_run_script():
    """A RUN command feeding cat keeps its heredoc body as data."""
    source = "FROM base\nRUN cat <<EOF\nRUN while :; do sleep 1; done\nEOF\n"
    assert not docker_shell_sites("images/example.Dockerfile", source)


@pytest.mark.parametrize(
    "source,count",
    [
        ("(( flags << shift ))\nwhile :; do sleep 1; done\n", 1),
        ("for ((i=1; i<(1<<n); i++)); do :; done\nwhile :; do sleep 1; done\n", 1),
        ("while ready && sleep 1; do :; done", 1),
        ("while true; sleep 1; do :; done", 1),
        ("while sleep 1; \\\n do :; done", 1),
        ("while :; do ! sleep 1; done", 1),
        ("while :; do 'sleep' 1; done", 1),
        ('while :; do "/bin/sleep" 1; done', 1),
        ("while :; do echo 'sleep'; done", 0),
        ("pause() { sleep 1; }; while ready; do pause; done", 1),
        ("while read x; do function later { sleep 1; }; done", 0),
        ("bash <<'EOF'\nwhile :; do sleep 1; done\nEOF\n", 1),
    ],
)
def test_reviewed_shell_literal_forms(source, count):
    """Recognize executable literal forms without treating arguments as commands."""
    assert sum(shell_sites("infra/example.sh", source).values()) == count


def test_docker_continued_comments_preserve_instruction():
    """Docker removes standalone comments before joining continued instructions."""
    source = "RUN while :; do \\\n# comment\n sleep 1; done\n"
    assert sum(docker_shell_sites("images/Dockerfile", source).values()) == 1


def test_docker_run_options_before_executable_heredoc():
    """BuildKit options do not turn a bare RUN heredoc into command input."""
    source = (
        "RUN --mount=type=cache,target=/tmp <<EOF\nwhile :; do sleep 1; done\nEOF\n"
    )
    assert sum(docker_shell_sites("images/Dockerfile", source).values()) == 1


def test_jsx_text_is_not_an_embedded_shell_template():
    """Rendered JSX text does not execute as a JavaScript template."""
    source = "<p>`while :; do sleep 1; done`</p>"
    assert not scan_shell("web/example.tsx", source)
