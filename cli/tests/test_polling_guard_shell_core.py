"""Cover direct shell waits and Docker shell-form instructions."""

import os
import shlex
import subprocess
from collections import Counter

import pytest

from scripts.polling_guard.common import Site
from scripts.polling_guard.shell import (
    docker_shell_sites,
    mask_shell,
    shell_commands,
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


def test_default_masking_keeps_an_ansi_c_dollar_marker():
    """The default mask retains the `$` of an ANSI-C word for the other scanners."""
    assert mask_shell("$'x'")[0] == "$"


def test_an_executable_newline_in_a_heredoc_substitution_stays_a_boundary():
    """A real newline in a heredoc substitution is a command boundary, not data."""
    source = "cat <<EOF\n$(while :; do echo hi\nsleep 1; done)\nEOF"
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


def test_an_ansi_c_newline_in_a_heredoc_substitution_stays_data():
    """A quoted newline inside a heredoc substitution is not a command boundary."""
    source = "cat <<EOF\n$(while :; do printf %s $'a\nb' sleep 1; done)\nEOF"
    assert not shell_sites("infra/example.sh", source)


def test_an_unreadable_delimiter_body_is_still_scanned():
    """An undecodable delimiter leaves its body visible, so a loop wait is found."""
    source = "cat <<$'\\cIEOF'\nwhile :; do sleep 1; done\nX\n"
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


def test_ansi_c_multiline_argument_stays_one_command():
    """A newline inside `$'...'` data does not close a command or a loop scope."""
    assert [command[0] for command in shell_commands("printf %s $'a\nb' sleep 1")] == [
        "printf"
    ]
    source = "while :; do printf %s $'a\nb' sleep 1; done"
    assert not shell_sites("infra/example.sh", source)
    source = "while :; do printf %s $'a\nb'; sleep 1; done"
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


def test_a_comment_parenthesis_does_not_close_a_substitution():
    """A `)` in a `#` comment stays inside the substitution that holds it."""
    source = "while :; do echo ${x:-$(echo hi # )\nsleep 1)}; done"
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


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


def test_loop_do_on_next_line_and_sleep_in_condition():
    """A next-line do preserves the repeated loop condition and body."""
    source = "while sleep 1\ndo\n echo ok\ndone\n"
    assert sum(shell_sites("infra/example.sh", source).values()) == 1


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


@pytest.mark.parametrize(
    "command,count",
    [
        (r"sl\eep 1", 1),
        (r"\sleep 1", 1),
        (r"/usr/bin/sl\eep 1", 1),
        (r"echo\ sleep 1", 0),
        (r"echo\;sleep 1", 0),
        (r"echo 'sl\eep 1'", 0),
        ("2>/dev/null sleep 1", 1),
        ("2> /dev/null sleep 1", 1),
        (">/dev/null sleep 1", 1),
        ("< /dev/null sleep 1", 1),
        ("2>&1 sleep 1", 1),
        ('2>"/dev/null" sleep 1', 1),
        ('>"/dev/null" echo sleep', 0),
        ('> "$target" echo sleep', 0),
        ('2>> "$log" sleep 1', 1),
        ("2>/dev/null </dev/null sleep 1", 1),
        ("echo 2>/dev/null sleep 1", 0),
        ("2 > /dev/null sleep 1", 0),
        ("sleep>/dev/null 1", 1),
    ],
)
def test_literal_shell_words_and_redirections(command, count):
    """Normalize literal words and redirections without counting arguments."""
    source = f"for item in once; do {command}; done"
    assert sum(shell_sites("scripts/example.sh", source).values()) == count


@pytest.mark.parametrize("command", [r"sl\eep 1", "2>/dev/null sleep 1"])
def test_shell_runtime_resolves_literal_wait_commands(command):
    """Use a harmless shell function to prove command resolution without waiting."""
    source = 'sleep() { printf "called:%s\\n" "$1"; }; '
    source += f"for item in once; do {command}; done"
    result = subprocess.run(
        ["/bin/sh", "-c", source], check=True, capture_output=True, text=True
    )
    assert result.stdout == "called:1\n"


@pytest.mark.parametrize(
    "source,count",
    [
        ("for((i=0;i<1;i++)); do sleep 1; done", 1),
        ("for ((i=0;i<1;i++)) do sleep 1; done", 1),
        ("for((i=0;i<1;i++)) do sleep 1; done", 1),
        ("while :; do docker run img \\\n sleep 10; done", 0),
        ("while :; do sl\\\neep 1; done", 1),
        ('while :; do echo "continued\\\nargument" sleep 1; done', 0),
        ('while :; do echo "multiline\nargument" sleep 1; done', 0),
        ("while :; do echo 'multiline\nargument' sleep 1; done", 0),
    ],
)
def test_shell_physical_lines_keep_command_context(source, count):
    """Shell continuations and quoted newlines do not start argument commands."""
    assert sum(shell_sites("scripts/example.sh", source).values()) == count


@pytest.mark.parametrize("header", ["for((i=0;i<1;i++));", "for ((i=0;i<1;i++))"])
def test_bash_arithmetic_loop_headers_execute(header):
    """Prove both arithmetic loop spellings with one harmless iteration."""
    result = subprocess.run(
        ["/bin/bash", "-c", f'{header} do printf "called\\n"; done'],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout == "called\n"


@pytest.mark.parametrize("wrapper", ["exec", "nice", "nohup", "timeout 5", "sudo"])
def test_unmodeled_shell_prefixes_require_manual_review(wrapper):
    """Keep execution-prefix inference outside this literal command contract."""
    assert not shell_sites("scripts/example.sh", f"while :; do {wrapper} sleep 1; done")


@pytest.mark.parametrize(
    "instruction", ["ONBUILD RUN", "HEALTHCHECK --interval=10s CMD"]
)
def test_deferred_and_health_docker_instructions_require_composition(instruction):
    """Later configuration composition owns health probes and deferred builds."""
    source = f"{instruction} while :; do sleep 1; done"
    assert not docker_shell_sites("images/Dockerfile", source)


@pytest.mark.parametrize(
    "expansion,count",
    [
        ("${sleep}", 0),
        ("${value:-sleep}", 0),
        ("${value:-${sleep}}", 0),
        ("${value#sleep}", 0),
        ('"${sleep}"', 0),
        ("${value:-$(sleep 0)}", 1),
        ("${value:-$(printf sleep)}", 0),
        ("${value:-${other:-$(sleep 0)}}", 1),
        ("${value:-$((1 + 2))}", 0),
        ("${value:-$((1 + $(sleep 0)))}", 1),
    ],
)
def test_parameter_data_is_not_a_command_but_substitution_executes(expansion, count):
    """Ignore parameter data while preserving commands in its substitutions."""
    source = f"for item in once; do echo {expansion}; done"
    assert sum(shell_sites("scripts/example.sh", source).values()) == count


def test_parameter_expansion_runtime_executes_only_substitution():
    """A harmless function shows when a parameter default executes a command."""
    source = (
        'unset sleep value; sleep() { printf "called"; }; '
        'for item in once; do printf "<%s>" "${sleep}" "${value:-$(sleep 0)}"; done'
    )
    result = subprocess.run(
        ["/bin/sh", "-c", source], check=True, capture_output=True, text=True
    )
    assert result.stdout == "<><called>"


@pytest.mark.parametrize(
    "command,count",
    [
        ("env -u NAME sleep 0", 1),
        ("env --unset NAME sleep 0", 1),
        ("env -uNAME sleep 0", 1),
        ("env --unset=NAME sleep 0", 1),
        ("env -i -u NAME RATE=1 sleep 0", 1),
        ("env -- sleep 0", 1),
        ("env -u sleep echo done", 0),
        ("env --unset sleep echo done", 0),
        ("env -u NAME echo sleep", 0),
    ],
)
def test_env_unset_option_operands_are_not_commands(command, count):
    """Skip env's literal unset operand before considering its command."""
    source = f"for item in once; do {command}; done"
    assert sum(shell_sites("scripts/example.sh", source).values()) == count


def test_env_unset_runtime_executes_the_following_command(tmp_path):
    """Exercise env's unset operand with a harmless local sleep executable."""
    command = tmp_path / "sleep"
    command.write_text('#!/bin/sh\nprintf "called:%s\\n" "$1"\n')
    command.chmod(0o700)
    source = f"for item in once; do env -u NAME {shlex.quote(str(command))} 0; done"
    result = subprocess.run(
        ["/bin/sh", "-c", source], check=True, capture_output=True, text=True
    )
    assert result.stdout == "called:0\n"
    assert sum(shell_sites("scripts/example.sh", source).values()) == 1


@pytest.mark.parametrize("delimiter", ["EOF", "'EOF'", '"EOF"'])
def test_docker_raw_heredoc_body_preserves_later_run(delimiter):
    """A data backslash before a delimiter cannot consume a later instruction."""
    source = (
        f"FROM base\nRUN cat <<{delimiter}\n# data\ntext\\\nEOF\n"
        "RUN while :; do sleep 1; done\n"
    )
    assert sum(docker_shell_sites("images/Dockerfile", source).values()) == 1


def test_docker_quoted_heredoc_runtime_ends_at_raw_delimiter():
    """A quoted shell heredoc ends even when its preceding data line has a slash."""
    source = "cat <<'EOF'\ntext\\\nEOF\nprintf 'after\\n'\n"
    result = subprocess.run(
        ["/bin/sh", "-c", source], check=True, capture_output=True, text=True
    )
    assert result.stdout == "text\\\nafter\n"


@pytest.mark.parametrize(
    "source,count",
    [
        ("for x in x; do echo \"${v:-'$(sleep 0)'}\"; done", 1),
        ("for x in x; do echo ${v:-'$(sleep 0)'}; done", 0),
        ('for x in x; do echo ${v:-$(echo "multi\nline" sleep 1)}; done', 0),
        ('for x in x; do echo ${v:-$(sleep 0 "multi\nline")}; done', 1),
        ("pause() { echo \\}; sleep 0; }; for x in x; do pause; done", 1),
        ("pause() { echo \\{; sleep 0; }; for x in x; do pause; done", 1),
        ("echo \\<<EOF\nfor x in x; do sleep 0; done\nEOF\n", 1),
        ("(( flags = 1\n << shift ))\nfor x in x; do sleep 0; done\n", 1),
        (
            'echo $((1 + $(printf "%s" ")" >/dev/null; '
            "for x in x; do sleep 0; done; printf 0)))",
            1,
        ),
        ("for x in x; do printf x &>/dev/null sleep 0; done", 0),
        ("for x in x; do printf x &>>/dev/null sleep 0; done", 0),
        ("for x in x; do &>/dev/null sleep 0; done", 1),
        ("for x in x; do X+=y sleep 0; done", 1),
        ("for x in x; do echo X+=y sleep 0; done", 0),
        ('for x in x; do case "$x" in done) sleep 0;; esac; done', 1),
        ('for x in x; do case "$x" in while|for) sleep 0;; esac; done', 1),
        ('for x in x; do case "$x" in sleep) echo done;; esac; done', 0),
        ('for x in x; do case "$x" in while|for) :;; esac; done; sleep 0', 0),
    ],
)
def test_reviewed_shell_quote_and_command_contexts(source, count):
    """Distinguish executable literals from shell data and structural operators."""
    assert sum(shell_sites("scripts/example.sh", source).values()) == count


@pytest.mark.parametrize("launcher", ["sh", "/bin/sh", "bash", "/bin/bash"])
def test_shell_stdin_path_qualified_launchers_execute(launcher):
    """A literal shell path executes a quoted stdin script just like its basename."""
    source = f"{launcher} <<'EOF'\nfor x in x; do sleep 0; done\nEOF\n"
    assert sum(shell_sites("scripts/example.sh", source).values()) == 1


def test_backslash_quoted_heredoc_data_is_not_executable():
    """A backslash-quoted delimiter disables expansion of heredoc data."""
    source = "cat <<\\EOF\nfor x in x; do sleep 0; done\nEOF\n"
    assert not shell_sites("scripts/example.sh", source)


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
def test_quoted_parameter_spy_runtime(shell):
    """Single quotes inside outer double quotes do not suppress substitution."""
    source = (
        "unset v; sleep() { printf called; }; "
        "for x in x; do printf '%s' \"${v:-'$(sleep 0)'}\"; done"
    )
    result = subprocess.run(
        [shell, "-c", source], check=True, capture_output=True, text=True
    )
    assert result.stdout == "'called'"


def test_bash_case_assignment_and_redirection_runtime(tmp_path):
    """A harmless Bash function records which literal command positions execute."""
    output = tmp_path / "output"
    source = (
        "sleep() { printf called; }; "
        "for x in done; do case $x in done) X+=y sleep 0;; esac; done; "
        f"for x in x; do printf x &>{shlex.quote(str(output))} sleep 0; done"
    )
    result = subprocess.run(
        ["/bin/bash", "-c", source], check=True, capture_output=True, text=True
    )
    assert result.stdout == "called"


def test_bash_arithmetic_substitution_runtime():
    """Quoted closing parentheses do not end nested command substitutions."""
    source = (
        "sleep() { printf called >&2; }; "
        'value=$((1 + $(printf "%s" ")" >/dev/null; '
        "for x in x; do sleep 0; done; printf 0))); printf '%s' \"$value\""
    )
    result = subprocess.run(
        ["/bin/bash", "-c", source], check=True, capture_output=True, text=True
    )
    assert result.stdout == "1"
    assert result.stderr == "called"


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
def test_path_qualified_shell_stdin_runtime(shell, tmp_path):
    """A temporary executable spies on shell-stdin scripts without sleeping."""
    spy = tmp_path / "sleep"
    spy.write_text("#!/bin/sh\nprintf called\n")
    spy.chmod(0o700)
    source = f"{shell} <<'EOF'\nfor x in x; do sleep 0; done\nEOF\n"
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")
    result = subprocess.run(
        ["/bin/sh", "-c", source], check=True, capture_output=True, text=True, env=env
    )
    assert result.stdout == "called"
