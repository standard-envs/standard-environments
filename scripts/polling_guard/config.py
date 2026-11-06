"""Find polling configuration, decoded commands, and deployment schedules."""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import textwrap
import tomllib
from collections import Counter
from pathlib import Path

from scripts.polling_guard.common import CONFIG_NAMES, Site, closing, config_enabled
from scripts.polling_guard.javascript import (
    JAVASCRIPT_SUFFIXES,
    astro_code,
    mask_javascript,
    mask_types,
)
from scripts.polling_guard.shell import mask_heredocs, mask_shell, shell_sites


def toml_commands(source: str) -> list[str]:
    """Decode task-table and component run commands before scanning shell syntax."""
    try:
        config = tomllib.loads(source)
    except tomllib.TOMLDecodeError:
        return [source]
    values = [config.get("run")]
    tasks = config.get("tasks", {})
    if isinstance(tasks, dict):
        values.extend(
            task.get("run") if isinstance(task, dict) else task
            for task in tasks.values()
        )
    return [
        command
        for value in values
        for command in (value if isinstance(value, list) else [value])
        if isinstance(command, str)
    ]


def yaml_run_commands(source: str) -> str:
    """Decode workflow run values and Compose shell command arrays."""
    lines = []
    for line in source.splitlines(keepends=True):
        command = re.fullmatch(
            r"\s*command:\s*\[\s*['\"]?(?:/bin/)?(?:ba)?sh['\"]?\s*,\s*"
            r"['\"]?-c['\"]?\s*,\s*('(?:''|[^'])*'|\"(?:\\.|[^\"\\])*\")\s*\]\s*\n?",
            line,
        )
        if command:
            value = command[1]
            if value.startswith("'"):
                lines.append(value[1:-1].replace("''", "'") + "\n")
            else:
                with contextlib.suppress(json.JSONDecodeError):
                    lines.append(json.loads(value) + "\n")
            continue
        scalar = re.fullmatch(r"\s*command:\s*([^\n]+?)\s*\n?", line)
        if scalar and not scalar[1].startswith("["):
            value = scalar[1]
            if value.startswith('"'):
                with contextlib.suppress(json.JSONDecodeError):
                    value = json.JSONDecoder().raw_decode(value)[0]
            elif value.startswith("'") and value.endswith("'"):
                value = value[1:-1].replace("''", "'")
            with contextlib.suppress(ValueError):
                args = shlex.split(value, comments=True)
                if (
                    len(args) >= 3
                    and args[0] in {"sh", "/bin/sh", "bash", "/bin/bash"}
                    and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", args[1])
                ):
                    lines.append(args[2] + "\n")
                    continue
        match = re.fullmatch(r"\s*(?:-\s*)?run:\s*(.+?)\s*\n?", line)
        if match and not match[1].startswith(("|", ">")):
            value = match[1].strip()
            double = re.match(r'"(?:\\.|[^"\\])*"', value)
            single = re.match(r"'(?:''|[^'])*'", value)
            if double:
                with contextlib.suppress(json.JSONDecodeError):
                    value = json.loads(double[0])
            elif single:
                value = single[0][1:-1].replace("''", "'")
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0]
            lines.append(value + "\n")
        else:
            lines.append(line)
    return "".join(lines)


def yaml_shell_commands(source: str) -> list[str]:
    """Separate executable YAML command values from metadata before shell parsing."""
    lines = source.splitlines(keepends=True)
    commands = []
    index = 0
    while index < len(lines):
        line = lines[index]
        block = re.fullmatch(r"(\s*)(?:-\s*)?run:\s*[|>][+-]?\s*(?:#.*)?\n?", line)
        if block:
            indent = len(block[1])
            body = []
            index += 1
            while index < len(lines):
                current = lines[index]
                if current.strip() and len(current) - len(current.lstrip()) <= indent:
                    break
                body.append(current)
                index += 1
            commands.append(textwrap.dedent("".join(body)))
            continue
        field = re.fullmatch(r"(\s*)command:\s*\n?", line)
        if field:
            indent = len(field[1])
            start = index - 1
            while start >= 0:
                previous = lines[start]
                if (
                    previous.strip()
                    and not previous.lstrip().startswith("#")
                    and len(previous) - len(previous.lstrip()) < indent
                ):
                    break
                start -= 1
            end = index + 1
            while end < len(lines):
                following = lines[end]
                if (
                    following.strip()
                    and not following.lstrip().startswith("#")
                    and len(following) - len(following.lstrip()) < indent
                ):
                    break
                end += 1
            service = "".join(lines[start + 1 : end])
            shell_entry = re.search(
                r"(?m)^\s*entrypoint:\s*\[\s*['\"]?(?:/bin/)?(?:ba)?sh['\"]?\s*,\s*['\"]?-c['\"]?\s*\]",
                service,
            )
            body_end = index + 1
            while body_end < end:
                item = lines[body_end]
                if item.strip() and len(item) - len(item.lstrip()) <= indent:
                    break
                body_end += 1
            body = lines[index + 1 : body_end]
            script_index = 0 if shell_entry else 2
            shell_command = (
                len(body) > 2
                and re.fullmatch(r"\s*-\s*['\"]?(?:/bin/)?(?:ba)?sh['\"]?\s*", body[0])
                and re.fullmatch(r"\s*-\s*['\"]?-c['\"]?\s*", body[1])
            )
            if (
                (shell_entry or shell_command)
                and len(body) > script_index
                and re.fullmatch(r"\s*-\s*[|>][+-]?\s*\n?", body[script_index])
            ):
                commands.append(textwrap.dedent("".join(body[script_index + 1 :])))
            index = body_end
            continue
        if re.match(r"\s*(?:(?:-\s*)?run|command):", line):
            decoded = yaml_run_commands(line)
            if decoded != line:
                commands.append(decoded)
        index += 1
    return commands


def compose_environment_sites(path: str, source: str) -> Counter[Site]:
    """Count quoted list assignments in Compose environment blocks."""
    sites: Counter[Site] = Counter()
    indent = None
    for line in source.splitlines():
        field = re.fullmatch(r"(\s*)environment:\s*(.*?)\s*", line)
        if field:
            indent = len(field[1]) if not field[2] else None
            entries = (
                field[2][1:-1]
                if field[2].startswith("[") and field[2].endswith("]")
                else ""
            )
        elif indent is not None and (not line.strip() or line.lstrip().startswith("#")):
            continue
        elif indent is not None and len(line) - len(line.lstrip()) > indent:
            entry = re.fullmatch(r"\s*-\s*(.*?)\s*(?:#.*)?", line)
            entries = entry[1] if entry else ""
        else:
            indent = None
            continue
        for match in re.finditer(
            r"(?:^|,)\s*(['\"])([A-Za-z_][A-Za-z_0-9]*)=([^'\"]*)\1\s*(?=,|$)", entries
        ):
            name, value = match[2], match[3]
            if name in CONFIG_NAMES and config_enabled(name, value):
                sites[Site(path, name, "polling-config")] += 1
    return sites


def deployment_sites(path: str, source: str) -> Counter[Site]:
    """Record systemd repeating timers and Compose health probes with their cadence."""
    sites: Counter[Site] = Counter()
    if path.endswith(".timer"):
        in_timer = False
        for line in source.splitlines():
            if line.strip().startswith("["):
                in_timer = line.strip() == "[Timer]"
            match = re.fullmatch(
                r"\s*(OnUnitActiveSec|OnUnitInactiveSec|OnCalendar)\s*=\s*([^#;]+?)\s*",
                line,
            )
            if in_timer and match:
                sites[Site(path, f"{match[1]}[{match[2]}]", "schedule")] += 1
        return sites
    if not re.search(r"(?:^|/)(?:docker-)?compose[^/]*\.ya?ml$", path):
        return sites
    lines = source.splitlines()
    for index, line in enumerate(lines):
        flow = re.fullmatch(r"\s*healthcheck:\s*\{(.*)\}\s*(?:#.*)?", line)
        if flow:
            fields = dict(
                re.findall(r"\b(test|interval|disable):\s*(\[[^]]*\]|[^,}]+)", flow[1])
            )
            test = fields.get("test", "").strip()
            disabled = fields.get("disable", "").strip().lower() == "true"
            none = re.fullmatch(r"\[\s*(['\"]?)NONE\1\s*\]", test, re.I)
            if test and not disabled and not none:
                symbol = f"healthcheck[{fields.get('interval', '30s').strip()};{test}]"
                sites[Site(path, symbol, "healthcheck")] += 1
            continue
        match = re.fullmatch(r"(\s*)healthcheck:\s*(?:#.*)?", line)
        if not match:
            continue
        indent = len(match[1])
        body = []
        for item in lines[index + 1 :]:
            if item.strip() and len(item) - len(item.lstrip()) <= indent:
                break
            body.append(item)
        fields = {}
        for offset, item in enumerate(body):
            field = re.fullmatch(r"\s*(test|interval|disable):\s*(.*?)\s*", item)
            if field:
                fields[field[1]] = field[2]
                if field[1] == "test" and not field[2]:
                    entries = []
                    field_indent = len(item) - len(item.lstrip())
                    for following in body[offset + 1 :]:
                        entry = re.fullmatch(r"\s*-\s+(.+?)\s*", following)
                        if (
                            not entry
                            or len(following) - len(following.lstrip()) < field_indent
                        ):
                            break
                        entries.append(entry[1])
                    if entries:
                        fields["test"] = "[" + ", ".join(entries) + "]"
        test = fields.get("test", "")
        disabled = re.fullmatch(r"true(?:\s*#.*)?", fields.get("disable", ""), re.I)
        none = re.fullmatch(r"\[\s*(['\"]?)NONE\1\s*\](?:\s*#.*)?", test, re.I)
        if test and not disabled and not none:
            symbol = f"healthcheck[{fields.get('interval', '30s')};{test}]"
            sites[Site(path, symbol, "healthcheck")] += 1
    return sites


def terraform_sites(path: str, source: str) -> Counter[Site]:
    """Count Cloud Scheduler resources by name and declared cadence."""
    sites: Counter[Site] = Counter()
    code = re.sub(r"#[^\n]*", lambda m: " " * len(m[0]), mask_javascript(source))
    for resource in re.finditer(
        r'\bresource\s+"google_cloud_scheduler_job"\s+"([\w-]+)"\s*\{', source
    ):
        if code[resource.start() : resource.start() + len("resource")] != "resource":
            continue
        end = closing(code, resource.end() - 1, "{", "}")
        body = source[resource.end() : end]
        for cadence in re.finditer(r'\bschedule\s*=\s*("[^"\n]*"|[^\n#}]+)', body):
            offset = resource.end() + cadence.start()
            if code[offset : offset + len("schedule")] != "schedule":
                continue
            value = cadence[1].strip().strip('"')
            sites[
                Site(
                    path,
                    f"google_cloud_scheduler_job.{resource[1]}[{value}]",
                    "schedule",
                )
            ] += 1
    return sites


def configuration_source(source: str, *, javascript: bool, suffix: str) -> str:
    """Ignore comments while retaining quoted deployment values."""
    if javascript:
        return mask_javascript(source, strings=False)
    comments = r"#[^\n]*"
    if suffix == ".tf":
        comments += r"|//[^\n]*|/\*[\s\S]*?\*/"
    elif suffix == ".timer":
        comments += r"|(?m:^\s*;[^\n]*)"
    return re.sub(
        r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|" + comments,
        lambda match: (
            match[0]
            if match[0].startswith(("'", '"'))
            else re.sub(r"[^\n]", " ", match[0])
        ),
        source,
    )


def mask_configuration_strings(source: str) -> str:
    """Mask quoted examples while retaining quoted configuration keys."""

    def masked(match: re.Match[str]) -> str:
        """Keep a literal setting key visible at its original offset."""
        text = match[0]
        if text.startswith(("'''", '"""')):
            return re.sub(r"[^\n]", " ", text)
        if text[1:-1] in CONFIG_NAMES and source[match.end() :].lstrip().startswith(
            (":", "=")
        ):
            return " " + text[1:-1] + " "
        return mask_shell(text)

    return re.sub(
        r"(?<![\w])(?:'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|"
        r"'(?:''|[^'\n])*'|\"(?:\\.|[^\"\\\n])*\")",
        masked,
        source,
    )


def configuration_sites(path: str, source: str) -> Counter[Site]:
    """Count configuration settings, schedules, and decoded deployment commands."""
    sites: Counter[Site] = Counter()
    suffix = Path(path).suffix
    if suffix == ".py":
        return sites
    if suffix == ".astro":
        source = astro_code(source)
    elif suffix == ".toml":
        for command in toml_commands(source):
            sites.update(shell_sites(path, command))
    elif suffix in {".yaml", ".yml"}:
        for command in yaml_shell_commands(source):
            sites.update(shell_sites(path, command))
        sites.update(deployment_sites(path, source))
        if re.search(r"(?:^|/)(?:docker-)?compose[^/]*\.ya?ml$", path):
            sites.update(compose_environment_sites(path, source))
    elif suffix == ".tf":
        sites.update(terraform_sites(path, source))
        sites.update(shell_sites(path, source))
    elif suffix == ".timer":
        sites.update(deployment_sites(path, source))
    elif Path(path).name == "Dockerfile" or Path(path).name.endswith(".Dockerfile"):
        source = re.sub(r"\\\s*\n", " ", source)
    javascript = suffix in JAVASCRIPT_SUFFIXES or suffix == ".astro"
    config_source = yaml_run_commands(source) if suffix in {".yaml", ".yml"} else source
    if suffix == ".toml":
        commands = toml_commands(source)
        if commands != [source]:
            config_source += "\n" + "\n".join(commands)
    config = configuration_source(config_source, javascript=javascript, suffix=suffix)
    code = mask_javascript(source) if javascript else config
    if suffix in {".yaml", ".yml", ".toml", ".tf"}:
        code = mask_configuration_strings(config)
    elif Path(path).name == "Dockerfile" or suffix == ".Dockerfile":
        code = mask_shell(mask_heredocs(config))
    elif suffix == ".sh" or not suffix:
        code = mask_shell(config)
    if javascript:
        config = mask_types(config, code)
        code = mask_types(code, code)
    literal = r"(?:\"([^\"\n]*)\"|'([^'\n]*)'|([^\s,'\";}}]+))"
    for name in CONFIG_NAMES:
        for match in re.finditer(
            rf"\b{re.escape(name)}['\"]?\s*(?::|=(?!=))\s*" + literal, config
        ):
            value = next(group for group in match.groups() if group is not None)
            if code[
                match.start() : match.start() + len(name)
            ] == name and config_enabled(name, value):
                sites[Site(path, name, "polling-config")] += 1
        for match in re.finditer(
            rf"\bname:\s*['\"]?{re.escape(name)}['\"]?\s*\n\s*value:\s*" + literal,
            config,
        ):
            value = next(group for group in match.groups() if group is not None)
            if code[match.start() : match.start() + 5] == "name:" and config_enabled(
                name, value
            ):
                sites[Site(path, name, "polling-config")] += 1
        if Path(path).name == "Dockerfile" or suffix == ".Dockerfile":
            for match in re.finditer(
                rf"(?im)^[ \t]*ENV[ \t]+{re.escape(name)}[ \t]+" + literal, config
            ):
                value = next(group for group in match.groups() if group is not None)
                if code[
                    match.start() : match.start() + len(match[0].lstrip())
                ].lstrip().startswith("ENV") and config_enabled(name, value):
                    sites[Site(path, name, "polling-config")] += 1
        if javascript:
            for match in re.finditer(
                rf"\bprocess\.env\[['\"]{re.escape(name)}['\"]\]\s*=(?!=)\s*" + literal,
                config,
            ):
                value = next(group for group in match.groups() if group is not None)
                if code[
                    match.start() : match.start() + len("process.env")
                ] == "process.env" and config_enabled(name, value):
                    sites[Site(path, name, "polling-config")] += 1
    return sites
