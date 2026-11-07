"""Cover decoded commands, settings, and deployment cadences."""

import json
import shutil
import subprocess
import sys
from collections import Counter

import pytest

from scripts import polling_policy as policy
from scripts.polling_guard.common import Site
from scripts.polling_guard.config import configuration_sites


def test_hidden_polling_configuration_is_counted() -> None:
    """Count watchfiles polling and Zero authorization recurrence."""
    source = (
        "export WATCHFILES_FORCE_POLLING=true\n"
        "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '5'\n"
        "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: '5'"
    )
    assert sum(configuration_sites("mise.toml", source).values()) == 3
    assert not configuration_sites("mise.toml", "WATCHFILES_FORCE_POLLING=false")


@pytest.mark.parametrize(
    "path,source",
    [
        ("infra/run.sh", 'echo "WATCHFILES_FORCE_POLLING=true"'),
        ("infra/job.yaml", 'description: "Example: WATCHFILES_FORCE_POLLING=true"'),
        ("infra/job.yaml", "run: 'echo \"WATCHFILES_FORCE_POLLING=true\"'"),
    ],
)
def test_quoted_configuration_examples_do_not_enable_polling(path, source):
    """Quoted diagnostics and descriptions do not set runtime configuration."""
    assert not configuration_sites(path, source)


@pytest.mark.parametrize(
    "path,source",
    [
        ("infra/run.sh", 'export WATCHFILES_FORCE_POLLING="true"'),
        ("infra/run.sh", 'echo "$(WATCHFILES_FORCE_POLLING=true run)"'),
        (
            ".github/workflows/job.yml",
            "jobs:\n  job:\n    steps:\n"
            '      - run: "export WATCHFILES_FORCE_POLLING=true"',
        ),
        (
            ".github/workflows/job.yml",
            "jobs:\n  job:\n    steps:\n"
            "      - run: 'echo \"$(WATCHFILES_FORCE_POLLING=true run)\"'",
        ),
        ("infra/job.yaml", '"WATCHFILES_FORCE_POLLING": "true"'),
        (
            "infra/job.yaml",
            'env:\n  - name: "WATCHFILES_FORCE_POLLING"\n    value: "true"',
        ),
    ],
)
def test_quoted_configuration_values_and_commands_still_count(path, source):
    """Real shell assignments and YAML setting keys remain visible."""
    assert sum(configuration_sites(path, source).values()) == 1


@pytest.mark.parametrize(
    "path,source",
    [
        ("mise.toml", "# WATCHFILES_FORCE_POLLING=true is forbidden"),
        (
            "services/zero/src/example.ts",
            "// Do not set WATCHFILES_FORCE_POLLING=true here",
        ),
        (
            "services/zero/src/example.ts",
            'const example = "WATCHFILES_FORCE_POLLING=true";',
        ),
    ],
)
def test_configuration_comments_and_examples_are_not_settings(path, source):
    """Commented settings and JavaScript example strings enable no recurrence."""
    assert not configuration_sites(path, source)


def test_environment_name_value_pairs_are_counted():
    """Deployment env-list entries count just like direct mapping entries."""
    source = "env:\n  - name: WATCHFILES_FORCE_POLLING\n    value: 'true'\n"
    assert sum(configuration_sites("infra/deployment.yaml", source).values()) == 1


@pytest.mark.parametrize(
    "name",
    ["ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS", "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS"],
)
def test_zero_interval_remains_a_security_recurrence(name):
    """Pinned Zero uses now plus zero; only undefined disables its interval."""
    assert sum(configuration_sites("infra/example.yaml", f"{name}: 0").values()) == 1


@pytest.mark.parametrize(
    "name",
    ["ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS", "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS"],
)
def test_zero_environment_word_undefined_is_not_a_disabled_interval(name):
    """Environment text is parsed as a numeric interval, not JavaScript undefined."""
    assert (
        sum(configuration_sites("infra/example.yaml", f"{name}: undefined").values())
        == 1
    )


@pytest.mark.parametrize(
    "source",
    [
        '[tasks.poll]\nrun = "while :; do sleep 1; done"\n',
        "[tasks.poll]\nrun = 'while :; do sleep 1; done'\n",
        '[tasks.poll]\nrun = """\nwhile :; do\nsleep 1\ndone\n"""\n',
        "[tasks.poll]\nrun = '''\nwhile :; do\nsleep 1\ndone\n'''\n",
        '[tasks.poll]\nrun = ["echo ready", "while :; do sleep 1; done"]\n',
        'run = "while :; do sleep 1; done"\n',
    ],
)
def test_toml_run_values_are_shell_commands(source):
    """Task strings and component commands execute after TOML removes quotes."""
    assert sum(configuration_sites("infra/tasks.toml", source).values()) == 1


@pytest.mark.parametrize(
    "value",
    [
        '"while :; do echo \\"done\\"; sleep 1; done"',
        "'while :; do echo ''done''; sleep 1; done'",
        "while :; do sleep 1; done",
    ],
)
def test_yaml_run_values_are_shell_commands(value):
    """Workflow scalar quotes surround the command, not its shell arguments."""
    source = f"jobs:\n  job:\n    steps:\n      - run: {value}\n"
    sites = configuration_sites(".github/workflows/example.yml", source)
    assert sum(sites.values()) == 1


@pytest.mark.parametrize("operator", ["==", "===", "!=", "!=="])
def test_setting_comparisons_are_not_assignments(operator):
    """Checks of a polling option do not enable a scheduler."""
    assert not configuration_sites(
        "scripts/example.mjs", f"WATCHFILES_FORCE_POLLING {operator} false"
    )


def test_deployment_poll_interval_is_inventoried():
    """Temporal's literal dynamic-config interval declares recurring file reads."""
    assert configuration_sites(
        "infra/service.yaml", "dynamicConfigClient:\n  pollInterval: 60s\n"
    ) == Counter({Site("infra/service.yaml", "pollInterval", "polling-config"): 1})


def test_mise_shorthand_task_runs_shell_command():
    """String task entries are executed; unrelated task metadata is not."""
    source = (
        '[tasks]\npoll = "while true; do sleep 5; done"\n[tasks.build]\n'
        'description = "while true; do sleep 5; done"\nrun = "echo ok"\n'
    )
    assert sum(configuration_sites("mise.toml", source).values()) == 1


def test_yaml_apostrophes_do_not_keep_commented_configuration():
    """A plain scalar apostrophe cannot quote a later YAML comment."""
    source = (
        "- name: Wait for worker's readiness\n"
        "  # ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: 5 is forbidden\n"
        "- name: Report worker's readiness\n"
        "  WATCHFILES_FORCE_POLLING: true\n"
    )
    assert configuration_sites("infra/example.yaml", source) == Counter(
        {Site("infra/example.yaml", "WATCHFILES_FORCE_POLLING", "polling-config"): 1}
    )


@pytest.mark.parametrize("path", ["mise.toml", "infra/job.tf"])
def test_quoted_descriptions_do_not_enable_polling_in_toml_or_terraform(path):
    """A quoted example does not set an actual polling variable."""
    source = 'description = "Example: WATCHFILES_FORCE_POLLING=true"\n'
    assert not configuration_sites(path, source)


def test_toml_run_command_keeps_quoted_executable_setting():
    """Decoded task commands still expose actual polling assignments."""
    source = '[tasks.watch]\nrun = "WATCHFILES_FORCE_POLLING=true ./watch"\n'
    assert Site("mise.toml", "WATCHFILES_FORCE_POLLING", "polling-config") in (
        configuration_sites("mise.toml", source)
    )
    multiline = '[tasks.watch]\nrun = """\nWATCHFILES_FORCE_POLLING=true ./watch\n"""\n'
    assert sum(configuration_sites("mise.toml", multiline).values()) == 1


@pytest.mark.parametrize(
    "test_value,disabled,count",
    [
        ("\n        - CMD\n        - curl\n        - /ready", "", 1),
        ('["NONE"]', "", 0),
        ("\n        - 'NONE'", "", 0),
        ("[CMD, curl, /ready]", "      disable: true # intentionally off\n", 0),
    ],
)
def test_compose_healthcheck_multiline_and_disabled_forms(test_value, disabled, count):
    """Track actual probes, including multiline lists, and ignore disabled checks."""
    source = (
        "services:\n  web:\n    healthcheck:\n"
        f"      test: {test_value}\n{disabled}      interval: 30s\n"
    )
    sites = configuration_sites("infra/compose.yaml", source)
    assert (
        sum(value for site, value in sites.items() if site.kind == "healthcheck")
        == count
    )
    if count:
        assert sites != configuration_sites(
            "infra/compose.yaml", source.replace("/ready", "/other")
        )


@pytest.mark.parametrize("value,count", [("true", 1), ("false", 0)])
def test_space_separated_docker_environment(value, count):
    """Docker ENV key value declarations enable the same setting as key=value."""
    sites = configuration_sites(
        "images/example/Dockerfile", f"ENV WATCHFILES_FORCE_POLLING {value}\n"
    )
    assert sum(sites.values()) == count


def test_terraform_scheduler_keeps_its_declared_cadence():
    """Only scheduler resources contribute their actual schedule."""
    path = "infra/example.tf"
    source = (
        '# resource "google_cloud_scheduler_job" "ignored" { schedule = "* * * * *" }\n'
        'resource "google_cloud_run_v2_job" "other" { schedule = "* * * * *" }\n'
        'resource "google_cloud_scheduler_job" "poll" {\n'
        '  schedule = "0 */6 * * *"\n}\n'
    )
    assert configuration_sites(path, source) == Counter(
        {Site(path, "google_cloud_scheduler_job.poll[0 */6 * * *]", "schedule"): 1}
    )
    assert configuration_sites(path, source) != configuration_sites(
        path, source.replace("0 */6", "5 */6")
    )


def test_systemd_timer_counts_only_repeating_entries():
    """Retain periodic cadence and ignore boot-only timer entries."""
    path = "infra/check.timer"
    source = "[Timer]\nOnBootSec=2min\nOnUnitActiveSec=5min\n"
    assert configuration_sites(path, source) == Counter(
        {Site(path, "OnUnitActiveSec[5min]", "schedule"): 1}
    )


def test_typescript_type_members_are_not_runtime_configuration():
    """Ignore declarations while retaining actual configuration assignments."""
    path = "web/src/example.ts"
    source = (
        "interface Config { pollInterval: number }\n"
        "const config = { pollInterval: 5 };\n"
    )
    assert configuration_sites(path, source) == Counter(
        {Site(path, "pollInterval", "polling-config"): 1}
    )


def test_python_configuration_remains_owned_by_python_scanner():
    """Avoid counting Python assignments in both component scanners."""
    source = 'os.environ["WATCHFILES_FORCE_POLLING"] = "true"\n'
    assert not configuration_sites("scripts/example.py", source)


def test_configuration_language_keeps_settings_and_decoded_commands_separate(tmp_path):
    """Config selection separates settings and decoded commands from source waits."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "job.toml").write_text(
        '[tasks.job]\nrun="while :; do read; sleep 1; done"\n'
    )
    (scripts / "job.ts").write_text(
        "const ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS = 300; setInterval(read, 1);"
    )
    (scripts / "env.example").write_text("WATCHFILES_FORCE_POLLING=true")
    (scripts / "job.py").write_text("WATCHFILES_FORCE_POLLING = True\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    actual = policy.inventory(tmp_path, language="config")
    assert actual == Counter(
        {
            Site("scripts/job.toml", "<shell>", "shell-loop-sleep"): 1,
            Site(
                "scripts/job.ts",
                "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS",
                "polling-config",
            ): 1,
            Site(
                "scripts/env.example", "WATCHFILES_FORCE_POLLING", "polling-config"
            ): 1,
        }
    )
    assert not policy.inventory(tmp_path, language="shell")
    assert policy.inventory(tmp_path, language="javascript") == Counter(
        {Site("scripts/job.ts", "<module>", "interval"): 1}
    )
    assert policy.inventory(tmp_path, language="python") == Counter(
        {Site("scripts/job.py", "WATCHFILES_FORCE_POLLING", "polling-config"): 1}
    )


def test_configuration_ledger_does_not_hide_javascript_or_shell_rows(tmp_path):
    """The ledger separates JS settings, direct shell and decoded commands."""
    rows = [
        dict(
            path=path,
            symbol="<module>",
            kind=kind,
            count=1,
            category="outstanding",
            reason="Existing wait awaits event conversion.",
        )
        for path, kind in [
            ("scripts/job.ts", "polling-config"),
            ("scripts/job.sh", "shell-loop-sleep"),
            ("scripts/job.yaml", "shell-loop-sleep"),
        ]
    ]
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"version": 1, "sites": rows}))
    assert set(policy.read_policy(ledger, language="config")) == {
        Site("scripts/job.ts", "<module>", "polling-config"),
        Site("scripts/job.yaml", "<module>", "shell-loop-sleep"),
    }
    assert set(policy.read_policy(ledger, language="shell")) == {
        Site("scripts/job.sh", "<module>", "shell-loop-sleep")
    }
    assert not policy.read_policy(ledger, language="javascript")


def test_config_cli_has_explicit_scope_and_preserves_ledger():
    """The config stage still requires a selected language and does not arm the hook."""
    before = policy.POLICY.read_bytes()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(policy.ROOT / "scripts/polling_policy.py"),
            "--language",
            "config",
            "--inventory",
        ],
        cwd=policy.ROOT.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    rows = json.loads(result.stdout)
    assert rows and all(not row["path"].endswith(".py") for row in rows)
    assert before == policy.POLICY.read_bytes()


def test_configuration_inventory_matches_reviewed_rows():
    """Configuration candidates retain reviewed identity, cadence and purpose."""
    assert not policy.violations(
        policy.inventory(policy.ROOT, language="config"),
        policy.read_policy(policy.POLICY, language="config"),
    )


def test_config_check_cli_matches_reviewed_rows():
    """The direct config comparison fails if any real reviewed row is retired early."""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(policy.ROOT / "scripts/polling_policy.py"),
            "--language",
            "config",
        ],
        cwd=policy.ROOT.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "candidates match" in result.stdout


@pytest.mark.parametrize(
    "entry,expected",
    [
        ('environment: ["WATCHFILES_FORCE_POLLING=true"]', 1),
        ("environment:\n      - 'WATCHFILES_FORCE_POLLING=0'", 1),
        ('environment: ["WATCHFILES_FORCE_POLLING=false"]', 0),
        ('description: "WATCHFILES_FORCE_POLLING=true"', 0),
    ],
)
def test_compose_quoted_environment_entries(entry, expected):
    """Compose list entries set environment values without their YAML quotes."""
    source = f"services:\n  web:\n    {entry}\n"
    assert sum(configuration_sites("infra/compose.yaml", source).values()) == expected


@pytest.mark.parametrize(
    "command,expected",
    [
        ("sh -c 'while true; do read x; sleep 5; done'", 1),
        ('/bin/sh -c "while true; do sleep 5; done"', 1),
        ("echo 'while true; do sleep 5; done'", 0),
        ("sh -c 'echo ready'", 0),
    ],
)
def test_compose_scalar_shell_command(command, expected):
    """A scalar shell invocation executes its quoted script argument."""
    source = f"services:\n  web:\n    command: {command}\n"
    assert sum(configuration_sites("infra/compose.yaml", source).values()) == expected


def test_compose_candidates_fail_real_cli_without_ledger_rows(tmp_path):
    """The actual Config check rejects enabled settings and scalar shell loops."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(
        policy.ROOT / "scripts/polling_policy.py", scripts / "polling_policy.py"
    )
    shutil.copytree(
        policy.ROOT / "scripts/polling_guard",
        scripts / "polling_guard",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    (tmp_path / "scripts/polling_policy.json").write_text('{"version": 1, "sites": []}')
    compose = tmp_path / "infra/compose.yaml"
    compose.parent.mkdir()
    compose.write_text(
        'services:\n  web:\n    environment: ["WATCHFILES_FORCE_POLLING=0"]\n'
        "    command: sh -c 'while true; do read x; sleep 5; done'\n"
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    command = [
        sys.executable,
        str(tmp_path / "scripts/polling_policy.py"),
        "--language",
        "config",
    ]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert "WATCHFILES_FORCE_POLLING" in result.stdout
    assert "shell-loop-sleep" in result.stdout
    compose.write_text(
        'services:\n  web:\n    environment: ["WATCHFILES_FORCE_POLLING=false"]\n'
        "    command: echo 'while true; do sleep 5; done'\n"
    )
    clean = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    compose.write_text(
        "services:\n  web:\n    environment:\n"
        '      WATCHFILES_FORCE_POLLING: "false "\n'
        "    healthcheck: {test: [CMD, curl, /ready], interval: 5s}\n"
        "    command: bash -ec 'while true; do sleep 5; done'\n"
    )
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    for candidate in ("WATCHFILES_FORCE_POLLING", "healthcheck", "shell-loop-sleep"):
        assert candidate in result.stdout
    compose.write_text("services: {web: {command: [echo, ready]}}\n")
    workflow = tmp_path / ".github/workflows/example.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "jobs:\n  check:\n    steps:\n      - shell: python\n        run: |\n"
        "          import time\n          while True: time.sleep(1)\n"
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert ".github/workflows/example.yml" in result.stdout
    assert "loop-sleep" in result.stdout


def test_workflow_metadata_cannot_change_heredoc_shell_parsing():
    """A YAML apostrophe cannot turn heredoc data into executable shell code."""
    source = (
        "name: A runner's test\non: push\n"
        "jobs:\n  example:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: |\n"
        "          cat <<EOF\n"
        "          while :; do sleep 1; done\n"
        "          EOF\n"
        "      - run: |\n"
        "          while :; do sleep 1; done\n"
    )
    assert configuration_sites(".github/workflows/example.yml", source) == Counter(
        {Site(".github/workflows/example.yml", "<shell>", "shell-loop-sleep"): 1}
    )
    assert not configuration_sites(
        ".github/workflows/example.yml",
        source.replace("      - run: |\n          while :; do sleep 1; done\n", ""),
    )


@pytest.mark.parametrize("entrypoint,expected", [("[sh, -c]", 1), ("[echo]", 0)])
def test_compose_folded_command_uses_shell_entrypoint(entrypoint, expected):
    """A Compose command list runs as shell only with a shell entrypoint."""
    source = (
        "services:\n  identity:\n"
        f"    entrypoint: {entrypoint}\n"
        "    command:\n      - >-\n"
        "        while :; do\n        sleep 1;\n        done\n"
    )
    assert sum(configuration_sites("infra/compose.yaml", source).values()) == expected


def test_compose_multiline_shell_command_list():
    """A shell command list executes the folded script as its third argument."""
    source = (
        "services:\n  worker:\n    command:\n"
        "      - sh\n      - -c\n      - >-\n"
        "        while :; do sleep 1; done\n"
    )
    assert sum(configuration_sites("infra/compose.yaml", source).values()) == 1


@pytest.mark.parametrize(
    "path,source,count",
    [
        ("mise.toml", '[env]\nWATCHFILES_FORCE_POLLING = ""\n', 1),
        ("infra/job.yaml", 'WATCHFILES_FORCE_POLLING: "false "\n', 1),
        ("infra/job.yaml", 'WATCHFILES_FORCE_POLLING: " true "\n', 1),
        ("infra/job.yaml", 'WATCHFILES_FORCE_POLLING: "false"\n', 0),
        ("images/demo/Dockerfile", 'ENV WATCHFILES_FORCE_POLLING ""\n', 1),
        ("images/demo/dev.Dockerfile", 'RUN echo "WATCHFILES_FORCE_POLLING=true"\n', 0),
        (
            "scripts/demo.js",
            "const help = `\nENV WATCHFILES_FORCE_POLLING true\n`;\n",
            0,
        ),
        ("scripts/demo.js", 'process.env["WATCHFILES_FORCE_POLLING"] = "true";\n', 1),
        (
            "infra/demo.tf",
            "// WATCHFILES_FORCE_POLLING=true\n/* WATCHFILES_FORCE_POLLING=true */\n",
            0,
        ),
        ("infra/demo.timer", "; WATCHFILES_FORCE_POLLING=true\n", 0),
    ],
)
def test_reviewed_literal_settings_and_comments(path, source, count):
    """Settings use full literal values while examples and comments stay inert."""
    assert sum(configuration_sites(path, source).values()) == count


@pytest.mark.parametrize(
    "command,count",
    [
        ("bash -ec 'while true; do sleep 5; done'", 1),
        ("\"sh -c 'while true; do sleep 5; done'\" # worker", 1),
        ('["sh", "-c", "while true; do sleep 5; done"]', 1),
        ('["sh", "-c", "echo ready"]', 0),
    ],
)
def test_compose_shell_invocation_forms(command, count):
    """Scalar and array shell invocations retain executable scripts."""
    assert (
        sum(
            configuration_sites(
                "infra/compose.yaml", f"services:\n  web:\n    command: {command}\n"
            ).values()
        )
        == count
    )


@pytest.mark.parametrize(
    "health,count",
    [
        ("{test: [CMD, curl, /ready], interval: 5s}", 1),
        ("{test: [NONE], interval: 5s}", 0),
        ("{test: [CMD, curl, /ready], disable: true}", 0),
    ],
)
def test_compose_flow_healthcheck(health, count):
    """Flow healthcheck mappings retain actual probes and disabled controls."""
    assert (
        sum(
            configuration_sites(
                "infra/compose.yaml", f"services:\n  web:\n    healthcheck: {health}\n"
            ).values()
        )
        == count
    )


def test_dockerfile_heredoc_environment_example_is_data():
    """Dockerfile heredoc body text is not an ENV instruction."""
    source = "RUN cat <<EOF\nENV WATCHFILES_FORCE_POLLING true\nEOF\n"
    assert not configuration_sites("images/demo/dev.Dockerfile", source)


def test_docker_environment_after_heredoc_retains_offsets():
    """A data heredoc cannot hide the following actual ENV instruction."""
    source = "RUN cat <<EOF\nhello\nEOF\nENV WATCHFILES_FORCE_POLLING true\n"
    assert configuration_sites("images/demo/Dockerfile", source) == Counter(
        {
            Site(
                "images/demo/Dockerfile", "WATCHFILES_FORCE_POLLING", "polling-config"
            ): 1
        }
    )


def test_compose_flow_healthcheck_keeps_quoted_delimiters():
    """Quoted command text cannot set disable or truncate the probe identity."""
    path = "infra/compose.yaml"
    source = (
        "services:\n  web:\n    healthcheck: {test: [CMD-SHELL, "
        "\"test -f /tmp/ready && echo '], disable: true, ok'\"]}\n"
    )
    sites = configuration_sites(path, source)
    assert sum(sites.values()) == 1
    assert sites != configuration_sites(path, source.replace("ok", "changed"))


def test_compose_unquoted_disabled_environment_is_not_counted():
    """The flow sequence terminator is not part of the environment value."""
    assert not configuration_sites(
        "infra/compose.yaml",
        "services:\n  web:\n    environment: [WATCHFILES_FORCE_POLLING=false]\n",
    )


@pytest.mark.parametrize(
    "item", ["'while :; do sleep 1; done'", "while :; do sleep 1; done"]
)
def test_compose_block_list_scalar_shell_script(item):
    """A block-list shell command executes its plain or quoted script argument."""
    source = (
        f"services:\n  web:\n    command:\n      - sh\n      - -c\n      - {item}\n"
    )
    assert sum(configuration_sites("infra/compose.yaml", source).values()) == 1


def test_exported_make_conditional_setting():
    """Make exports its conditional literal assignment to recipe processes."""
    assert (
        sum(
            configuration_sites(
                "Makefile", "export WATCHFILES_FORCE_POLLING ?= true\n"
            ).values()
        )
        == 1
    )
    assert not configuration_sites(
        "Makefile", "export WATCHFILES_FORCE_POLLING ?= false\n"
    )


def test_flow_kubernetes_environment_mapping():
    """A flow env entry retains its name and literal value in either key order."""
    source = 'env: [{value: "true", name: WATCHFILES_FORCE_POLLING}]\n'
    assert sum(configuration_sites("infra/deployment.yaml", source).values()) == 1
    assert not configuration_sites(
        "infra/deployment.yaml", source.replace("true", "false")
    )


def test_docker_healthcheck_instructions():
    """Docker HEALTHCHECK keeps its cadence and command and excludes NONE."""
    path = "images/demo/Dockerfile"
    source = "FROM scratch\nHEALTHCHECK --interval=5s CMD curl -f /ready\n"
    assert sum(configuration_sites(path, source).values()) == 1
    assert configuration_sites(path, source) != configuration_sites(
        path, source.replace("5s", "10s")
    )
    assert not configuration_sites(path, "FROM scratch\nHEALTHCHECK NONE\n")


def test_python_workflow_step_and_inherited_shell():
    """Python workflow runs use the Python scanner and Config ledger scope."""
    path = ".github/workflows/example.yml"
    source = (
        "defaults:\n  run:\n    shell: python\njobs:\n  check:\n    steps:\n"
        "      - run: |\n          import time\n          while True: time.sleep(1)\n"
    )
    sites = configuration_sites(path, source)
    assert sites == Counter({Site(path, "<module>", "loop-sleep"): 1})
    assert policy.site_language(next(iter(sites))) == "config"
    assert not configuration_sites(
        path, source.replace("while True: time.sleep(1)", "time.sleep(1)")
    )


def test_yaml_anchors_reuse_and_cycles_are_bounded():
    """Repeated aliases count each occurrence and self-reference terminates."""
    source = (
        'defaults: &item {name: WATCHFILES_FORCE_POLLING, value: "true"}\n'
        "env: [*item, *item]\ncycle: &cycle [*cycle]\n"
    )
    assert sum(configuration_sites("infra/job.yaml", source).values()) == 2


def test_workflow_shell_override_and_empty_setting():
    """Step shell overrides defaults; shell assignments preserve empty values."""
    path = ".github/workflows/example.yml"
    source = (
        "defaults:\n  run:\n    shell: bash\njobs:\n  x:\n    steps:\n"
        "      - shell: python\n        run: |\n"
        "          import time\n          while True: time.sleep(1)\n"
        "      - run: 'export WATCHFILES_FORCE_POLLING=\"\"'\n"
    )
    assert configuration_sites(path, source) == Counter(
        {
            Site(path, "<module>", "loop-sleep"): 1,
            Site(path, "WATCHFILES_FORCE_POLLING", "polling-config"): 1,
        }
    )


def test_workflow_schedule_alone_is_not_a_polling_site():
    """A cron trigger alone does not establish a repeated state read."""
    source = (
        "on: {schedule: [{cron: '*/5 * * * *'}]}\n"
        "jobs: {job: {steps: [{run: 'echo done'}]}}\n"
    )
    assert not configuration_sites(".github/workflows/example.yml", source)


def test_yaml_custom_tags_are_composed_without_object_construction():
    """Node composition reads tags without invoking YAML constructors."""
    source = "item: !!python/object/apply:os.system ['false']\n"
    assert not configuration_sites("infra/job.yaml", source)


@pytest.mark.parametrize(
    "shell,body,kind",
    [
        ("bash", "while :; do sleep ${{ vars.INTERVAL }}; done", "shell-loop-sleep"),
        (
            "python",
            "import time\nwhile True: time.sleep(${{ vars.INTERVAL }})",
            "loop-sleep",
        ),
    ],
)
def test_workflow_expressions_are_not_evaluated(shell, body, kind):
    """Mask expression values while retaining visible recurring control flow."""
    path = ".github/workflows/example.yml"
    body = body.replace("\n", "\n          ")
    source = (
        f"jobs:\n  check:\n    steps:\n      - shell: {shell}\n"
        f"        run: |\n          {body}\n"
    )
    assert sum(site.kind == kind for site in configuration_sites(path, source)) == 1


def test_compose_merged_entrypoint_and_override():
    """Resolve a service's literal merged entrypoint without scanning the template."""
    source = (
        "x-shell: &shell {entrypoint: [sh, -c]}\nservices:\n  worker:\n"
        "    <<: *shell\n    command: ['while :; do sleep 1; done']\n"
    )
    path = "infra/compose.yaml"
    assert sum(configuration_sites(path, source).values()) == 1
    assert not configuration_sites(
        path, source.replace("    command:", "    entrypoint: [echo]\n    command:")
    )


def test_configuration_interval_edits_need_manual_review():
    """Equal site/count identities do not detect changes to setting values."""
    path = "infra/temporal/config.yaml"
    before = configuration_sites(path, "pollInterval: 60s\n")
    after = configuration_sites(path, "pollInterval: 1ms\n")
    assert before == after == Counter({Site(path, "pollInterval", "polling-config"): 1})
    assert not policy.violations(after, dict(before))


def test_terraform_heredoc_schedule():
    """Literal heredoc cadence changes alter scheduler identities."""
    path = "infra/main.tf"
    source = (
        'resource "google_cloud_scheduler_job" "poll" {\n'
        " schedule = <<-EOT\n  */5 * * * *\n  EOT\n}\n"
    )
    assert (
        configuration_sites(path, source)[
            Site(path, "google_cloud_scheduler_job.poll[*/5 * * * *]", "schedule")
        ]
        == 1
    )
    assert configuration_sites(path, source) != configuration_sites(
        path, source.replace("*/5", "*/7")
    )


def test_healthcheck_cadence_fields_affect_identity():
    """Configured steady and startup cadences are retained for both YAML styles."""
    path = "infra/compose.yaml"
    for health in (
        "{test: [CMD, curl], interval: 5s, start_period: 10m, start_interval: 1s}",
        "\n      test: [CMD, curl]\n      interval: 5s"
        "\n      start_period: 10m\n      start_interval: 1s",
    ):
        sites = configuration_sites(
            path, f"services:\n  web:\n    healthcheck: {health}\n"
        )
        assert sites == Counter(
            {
                Site(
                    path,
                    "healthcheck[5s;start_period=10m;start_interval=1s;[CMD, curl]]",
                    "healthcheck",
                ): 1
            }
        )


def test_timer_resets_and_fixed_date():
    """Resets clear all timer types and fixed dates do not repeat."""
    path = "infra/check.timer"
    source = (
        "[Timer]\nOnUnitActiveSec=5min\nOnCalendar=daily\nOnBootSec=\n"
        "OnUnitInactiveSec=2min\nOnCalendar=weekly\n"
        "OnCalendar=2027-01-02 03:04:05\nOnCalendar=2027-01-02 *:04:05\n"
    )
    assert configuration_sites(path, source) == Counter(
        {
            Site(path, "OnUnitInactiveSec[2min]", "schedule"): 1,
            Site(path, "OnCalendar[weekly]", "schedule"): 1,
            Site(path, "OnCalendar[2027-01-02 *:04:05]", "schedule"): 1,
        }
    )


@pytest.mark.parametrize(
    "reset",
    [
        "OnActiveSec",
        "OnBootSec",
        "OnStartupSec",
        "OnUnitActiveSec",
        "OnUnitInactiveSec",
        "OnCalendar",
    ],
)
def test_systemd_empty_assignment_resets_all_timer_types(reset):
    """Every supported empty timer setting clears all previous assignments."""
    path = "infra/check.timer"
    source = (
        f"[Timer]\nOnUnitActiveSec=5min\nOnCalendar=daily\n{reset}=\n"
        "OnCalendar=weekly\n"
    )
    assert configuration_sites(path, source) == Counter(
        {Site(path, "OnCalendar[weekly]", "schedule"): 1}
    )


@pytest.mark.parametrize(
    "entry,command,expected",
    [
        ("[sh, -ec]", "['while :; do sleep 5; done']", 1),
        ("[sh, -c, 'while :; do sleep 5; done']", None, 1),
        ("[sh, -c, 'echo ready']", "['while :; do sleep 5; done']", 0),
        ("[echo, -c]", "['while :; do sleep 5; done']", 0),
        ("/bin/sh", "['-c', 'while :; do sleep 5; done']", 1),
        ("sh -c", "['while :; do sleep 5; done']", 1),
        ("sh -c 'while :; do sleep 5; done'", None, 1),
        ("sh -c 'echo ready'", "['while :; do sleep 5; done']", 0),
        ("/bin/echo", "['-c', 'while :; do sleep 5; done']", 0),
        ("[echo]", "[sh, -c, 'while :; do sleep 5; done']", 0),
        ("[sh]", "[-ec, 'while :; do sleep 5; done']", 1),
    ],
)
def test_compose_entrypoint_shell_script(entry, command, expected):
    """Scan the script selected by literal shell entrypoint arguments."""
    source = f"services:\n  web:\n    entrypoint: {entry}\n"
    if command is not None:
        source += f"    command: {command}\n"
    assert sum(configuration_sites("infra/compose.yaml", source).values()) == expected


@pytest.mark.parametrize(
    "path,source,expected",
    [
        ("mise.toml", '[tasks.note]\nrun = "echo WATCHFILES_FORCE_POLLING=true"', 0),
        (
            "mise.toml",
            '[tasks.watch]\nrun = "env WATCHFILES_FORCE_POLLING=true watch"',
            1,
        ),
        ("Dockerfile", "RUN echo WATCHFILES_FORCE_POLLING=true", 0),
        ("Dockerfile", "RUN WATCHFILES_FORCE_POLLING=true watch", 1),
        ("infra/example.sh", "echo WATCHFILES_FORCE_POLLING=true", 0),
        ("infra/example.sh", "FOO='quoted' WATCHFILES_FORCE_POLLING=true watch", 1),
        ("infra/example.sh", "export WATCHFILES_FORCE_POLLING=true", 1),
        ("infra/example.yml", "run: echo WATCHFILES_FORCE_POLLING=true", 0),
    ],
)
def test_shell_setting_requires_assignment_position(path, source, expected):
    """Printed arguments do not set the environment; command prefixes do."""
    assert sum(configuration_sites(path, source).values()) == expected


def test_compose_scalar_healthcheck_identity():
    """Record the scalar probe and its declared interval exactly."""
    path = "infra/compose.yaml"
    source = "services: {web: {healthcheck: {test: 'curl -f /ready', interval: 5s}}}"
    assert configuration_sites(path, source) == Counter(
        {Site(path, "healthcheck[5s;'curl -f /ready']", "healthcheck"): 1}
    )


def test_terraform_ignores_schedule_in_unrelated_heredoc():
    """Heredoc payload text cannot add a scheduler resource attribute."""
    path = "infra/example.tf"
    source = (
        'resource "google_cloud_scheduler_job" "poll" {\n'
        '  description = <<EOT\nschedule = "* * * * *"\nEOT\n'
        '  schedule = "0 * * * *"\n}\n'
    )
    assert configuration_sites(path, source) == Counter(
        {Site(path, "google_cloud_scheduler_job.poll[0 * * * *]", "schedule"): 1}
    )


def test_systemd_timer_continuations_record_full_value():
    """A continuation contributes to the logical calendar expression."""
    path = "infra/check.timer"
    source = "[Timer]\nOnCalendar=Mon..Fri *-*-* \\\n  12:00:00\n"
    assert configuration_sites(path, source) == Counter(
        {Site(path, "OnCalendar[Mon..Fri *-*-* 12:00:00]", "schedule"): 1}
    )
    assert configuration_sites(path, source) != configuration_sites(
        path, source.replace("12:00:00", "12:05:00")
    )


@pytest.mark.parametrize(
    "target",
    ["process.env.WATCHFILES_FORCE_POLLING", "process.env['WATCHFILES_FORCE_POLLING']"],
)
@pytest.mark.parametrize("operator", ["||=", "??="])
def test_javascript_literal_logical_environment_assignment(target, operator):
    """Conditional writes of an enabling literal can activate polling."""
    path = "web/src/example.ts"
    assert configuration_sites(path, f'{target} {operator} "true"') == Counter(
        {Site(path, "WATCHFILES_FORCE_POLLING", "polling-config"): 1}
    )
    assert not configuration_sites(path, f'{target} {operator} "false"')


@pytest.mark.parametrize(
    "command,expected",
    [
        ("declare -x WATCHFILES_FORCE_POLLING=true", 1),
        ("declare -rx WATCHFILES_FORCE_POLLING=true", 1),
        ("typeset -x WATCHFILES_FORCE_POLLING=true", 1),
        ("f() { local -x WATCHFILES_FORCE_POLLING=true; }", 1),
        ("declare WATCHFILES_FORCE_POLLING=true", 0),
        ("declare +x WATCHFILES_FORCE_POLLING=true", 0),
        ("echo declare -x WATCHFILES_FORCE_POLLING=true", 0),
    ],
)
def test_exporting_bash_declarations(command, expected):
    """Only literal declarations with an export attribute export this setting."""
    assert sum(configuration_sites("scripts/example.sh", command).values()) == expected


@pytest.mark.parametrize(
    "path,source",
    [
        (
            "Dockerfile",
            'SHELL ["/bin/bash", "-c"]\nRUN declare -x WATCHFILES_FORCE_POLLING=true',
        ),
        (
            ".github/workflows/check.yml",
            "jobs:\n  check:\n    steps:\n      - shell: bash\n"
            "        run: declare -x WATCHFILES_FORCE_POLLING=true\n",
        ),
        (
            "infra/compose.yaml",
            "services:\n  web:\n    command: "
            "bash -c 'declare -x WATCHFILES_FORCE_POLLING=true'\n",
        ),
    ],
)
def test_exporting_declarations_in_decoded_commands(path, source):
    """Decoded shell entrypoints use the same exporting declaration rules."""
    assert sum(configuration_sites(path, source).values()) == 1


@pytest.mark.parametrize(
    "path", ["infra/.env", "infra/.env.example", "scripts/env.example"]
)
def test_dotenv_whitespace_and_shell_data(path):
    """Dotenv spacing sets values without interpreting printed shell text."""
    name = "WATCHFILES_FORCE_POLLING"
    assert configuration_sites(path, f"{name} = true\n") == Counter(
        {Site(path, name, "polling-config"): 1}
    )
    assert not configuration_sites(path, f"{name} = false\n")
    assert not configuration_sites(path, f"echo {name} = true\n")
    assert not configuration_sites("scripts/example.sh", f"{name} = true\n")


def test_yaml_run_only_in_workflow_and_composite_steps():
    """Decode executable step fields, but leave data and job metadata alone."""
    command = "while :; do sleep 5; done"
    assert not configuration_sites("infra/config.yaml", f"run: '{command}'\n")
    workflow = ".github/workflows/build.yml"
    source = (
        f"run: '{command}'\njobs:\n  build:\n    run: '{command}'\n"
        f"    steps:\n      - run: '{command}'\n"
        f"      - with: {{run: '{command}'}}\n"
    )
    assert configuration_sites(workflow, source) == Counter(
        {Site(workflow, "<shell>", "shell-loop-sleep"): 1}
    )
    action = ".github/actions/build/action.yml"
    composite = (
        "runs:\n  using: composite\n  steps:\n    - shell: bash\n"
        f"      run: '{command}'\n"
    )
    assert configuration_sites(action, composite) == Counter(
        {Site(action, "<shell>", "shell-loop-sleep"): 1}
    )
    assert not configuration_sites(action, composite.replace("composite", "node20"))
    assert not configuration_sites(
        "infra/compose.yaml", f"services:\n  web:\n    run: '{command}'\n"
    )


@pytest.mark.parametrize("hook", ["post_start", "pre_stop", "pre_start"])
@pytest.mark.parametrize(
    "command",
    ["[sh, -c, 'while :; do sleep 5; done']", "sh -c 'while :; do sleep 5; done'"],
)
def test_compose_lifecycle_commands_are_independent_of_entrypoint(hook, command):
    """A hook's explicit shell invocation does not use the service entrypoint."""
    path = "infra/compose.yaml"
    source = (
        f"services:\n  worker:\n    entrypoint: [echo]\n"
        f"    {hook}:\n      - command: {command}\n"
    )
    assert configuration_sites(path, source) == Counter(
        {Site(path, "<shell>", "shell-loop-sleep"): 1}
    )
    assert not configuration_sites(
        path, source.replace(command, "[echo, 'while :; do sleep 5; done']")
    )
    assert not configuration_sites(path, source.replace(hook, "labels"))


@pytest.mark.parametrize(
    "zone", ["America/New_York", "Europe/Paris", "Etc/GMT+5", "CET"]
)
def test_systemd_fixed_calendar_with_named_zone_is_not_recurring(zone):
    """A fixed date and time with a named zone retains one-shot treatment."""
    path = "infra/check.timer"
    assert not configuration_sites(
        path, f"[Timer]\nOnCalendar=2027-01-02 03:04:05 {zone}\n"
    )
    repeated = f"[Timer]\nOnCalendar=2027-01-02 *:04:05 {zone}\n"
    assert configuration_sites(path, repeated) == Counter(
        {Site(path, f"OnCalendar[2027-01-02 *:04:05 {zone}]", "schedule"): 1}
    )


@pytest.mark.parametrize(
    "prefix",
    [
        "env -i",
        "env --ignore-environment",
        "env -u OTHER",
        "env --unset OTHER",
        "env --unset=OTHER",
        "env -i --",
    ],
)
def test_shell_env_literal_options_before_setting(prefix):
    """Known env options retain their operands before a setting assignment."""
    path = "infra/example.sh"
    name = "WATCHFILES_FORCE_POLLING"
    assert configuration_sites(path, f"{prefix} {name}=true watch") == Counter(
        {Site(path, name, "polling-config"): 1}
    )
    assert not configuration_sites(path, f"{prefix} {name}=false watch")
    assert not configuration_sites(path, f"{prefix} echo {name}=true")
    assert not configuration_sites(path, f"echo {prefix} {name}=true")


def test_unknown_env_options_require_manual_review():
    """Unrecognized env options are not treated as a literal assignment prefix."""
    assert not configuration_sites(
        "infra/example.sh", "env --unknown WATCHFILES_FORCE_POLLING=true watch"
    )


@pytest.mark.parametrize(
    "instructions,expected",
    [
        (
            "HEALTHCHECK CMD old\nHEALTHCHECK --interval=5s CMD new\n",
            ["healthcheck[5s;--interval=5s CMD new]"],
        ),
        ("HEALTHCHECK CMD old\nHEALTHCHECK NONE\n", []),
        (
            "HEALTHCHECK CMD old\nFROM scratch AS final\nHEALTHCHECK CMD new\n",
            ["healthcheck[30s;CMD old]", "healthcheck[30s;CMD new]"],
        ),
        ("HEALTHCHECK NONE\n", []),
    ],
)
def test_docker_healthcheck_effective_per_stage(instructions, expected):
    """Only the last healthcheck in each independently targetable stage counts."""
    path = "images/example/Dockerfile"
    source = "FROM scratch AS first\n" + instructions
    assert configuration_sites(path, source) == Counter(
        {Site(path, identity, "healthcheck"): 1 for identity in expected}
    )


@pytest.mark.parametrize(
    "command,expected",
    [
        ("[bash, --noprofile, -c, 'while :; do sleep 5; done']", 1),
        ("[bash, --noprofile, --norc, -ec, 'while :; do sleep 5; done']", 1),
        ("[bash, --noprofile, -eu, -c, 'while :; do sleep 5; done']", 1),
        ("[bash, -eu, -c, 'while :; do sleep 5; done']", 1),
        ("[bash, -e, --noprofile, -c, 'while :; do sleep 5; done']", 0),
        ("[bash, --unknown, -c, 'while :; do sleep 5; done']", 0),
        ("[echo, --noprofile, -c, 'while :; do sleep 5; done']", 0),
    ],
)
def test_compose_bash_literal_options_before_script(command, expected):
    """Recognize supported literal Bash invocation flags before -c."""
    source = f"services:\n  web:\n    command: {command}\n"
    assert sum(configuration_sites("infra/compose.yaml", source).values()) == expected


@pytest.mark.parametrize(
    "path,source,expected",
    [
        ("web/src/env.ts", 'process.env["WATCHFILES_FORCE_POLLING"] = "true";', 1),
        ("web/src/.env.ts", 'process.env["WATCHFILES_FORCE_POLLING"] = "true";', 1),
        ("infra/env.yaml", "pollInterval: 10s\n", 1),
        ("infra/env.toml", '[tasks.poll]\nrun = "while :; do sleep 1; done"\n', 1),
        ("services/api/migrations/env.py", "WATCHFILES_FORCE_POLLING = True\n", 0),
        ("infra/.env.example", "WATCHFILES_FORCE_POLLING=false\n", 0),
        ("infra/env.example", "WATCHFILES_FORCE_POLLING=true\n", 1),
    ],
)
def test_env_named_source_uses_its_language(path, source, expected):
    """Code and config suffixes take precedence over dotenv-like names."""
    assert sum(configuration_sites(path, source).values()) == expected


@pytest.mark.parametrize("entry", ["null", "~", "NULL", "'null'"])
def test_compose_null_entrypoint_keeps_command_argv(entry):
    """YAML null uses the inherited entrypoint; quoted null remains text."""
    path = "infra/compose.yaml"
    source = (
        f"services:\n  web:\n    entrypoint: {entry}\n"
        "    command: [sh, -c, 'while :; do sleep 5; done']\n"
    )
    assert sum(configuration_sites(path, source).values()) == (entry != "'null'")


def test_workflow_service_literal_health_options():
    """Job service health flags retain the service, cadence and probe identity."""
    path = ".github/workflows/check.yml"
    source = (
        "jobs:\n  build:\n    services:\n      db:\n        image: postgres:18\n"
        '        options: >-\n          --health-cmd "pg_isready -U ge" '
        "--health-interval 10s\n"
        "          --health-timeout 5s --health-retries 5\n"
    )
    site = Site(
        path,
        "service-healthcheck[build.db;10s;pg_isready -U ge;timeout=5s;retries=5]",
        "healthcheck",
    )
    assert configuration_sites(path, source) == Counter({site: 1})
    assert configuration_sites(path, source.replace("10s", "5s")) != Counter({site: 1})
    assert not configuration_sites(
        path, source.replace('--health-cmd "pg_isready -U ge"', "--no-healthcheck")
    )
    assert not configuration_sites(path, source.replace("services:", "metadata:"))


def test_tracked_ci_workflow_service_health_is_reviewed():
    """The current CI postgres probe has an exact audited sampling site."""
    path = ".github/workflows/ci.yml"
    source = (policy.ROOT / path).read_text()
    site = Site(
        path,
        "service-healthcheck[python-tests.postgres;10s;"
        "pg_isready -U ge -d ge_test_ci;timeout=5s;retries=5]",
        "healthcheck",
    )
    assert configuration_sites(path, source)[site] == 1
    assert policy.read_policy(policy.POLICY, language="config")[site] == 1


def test_lifecycle_scalar_argv_is_not_an_implicit_shell():
    """Bare scalar hook words are argv; an explicit shell executes its script."""
    path = "infra/compose.yaml"
    source = (
        "services:\n  web:\n    post_start:\n"
        "      - command: 'while true; do sleep 5; done'\n"
    )
    assert not configuration_sites(path, source)
    assert configuration_sites(
        path,
        source.replace(
            "'while true; do sleep 5; done'", "sh -c 'while true; do sleep 5; done'"
        ),
    ) == Counter({Site(path, "<shell>", "shell-loop-sleep"): 1})
