"""Find polling configuration, decoded commands, and deployment schedules."""

from __future__ import annotations

import re
import shlex
import textwrap
import tomllib
from collections import Counter
from pathlib import Path

import yaml

from scripts.polling_guard.common import CONFIG_NAMES, Site, closing, config_enabled
from scripts.polling_guard.javascript import (
    LexicalAnalysis,
    Mode,
    SourceDocument,
    analyze_batch,
)
from scripts.polling_guard.python import scan_python
from scripts.polling_guard.shell import mask_heredocs, mask_shell, shell_sites

JS_MODES: dict[str, Mode] = {
    ".js": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".jsx": "jsx",
    ".ts": "ts",
    ".mts": "ts",
    ".cts": "ts",
    ".tsx": "tsx",
    ".astro": "astro",
}


def toml_commands(source: str) -> list[str]:
    """Decode task-table and component run commands before scanning shell syntax."""
    # Windows overrides and custom interpreters/shebangs require manual review.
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


def yaml_mapping(
    node: yaml.Node, parents: frozenset[int] = frozenset()
) -> dict[str, yaml.Node]:
    """Resolve literal YAML merge keys without constructing objects or cycles."""
    if not isinstance(node, yaml.MappingNode) or id(node) in parents:
        return {}
    parents = parents | {id(node)}
    merged: dict[str, yaml.Node] = {}
    explicit: dict[str, yaml.Node] = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode):
            continue
        if key.value == "<<":
            sources = value.value if isinstance(value, yaml.SequenceNode) else [value]
            for source in sources:
                for name, child in yaml_mapping(source, parents).items():
                    merged.setdefault(name, child)
        else:
            explicit[key.value] = value
    return merged | explicit


def yaml_scalar(node: yaml.Node | None) -> str | None:
    """Read a YAML scalar as source text without resolving application expressions."""
    return node.value if isinstance(node, yaml.ScalarNode) else None


def yaml_command(node: yaml.Node | None, entrypoint: yaml.Node | None) -> str | None:
    """Return a literal Compose shell script from scalar or sequence syntax."""
    if isinstance(node, yaml.ScalarNode):
        try:
            args = shlex.split(node.value, comments=True)
        except ValueError:
            return None
    elif isinstance(node, yaml.SequenceNode):
        args = []
        for item in node.value:
            value = yaml_scalar(item)
            if value is None:
                return None
            args.append(value)
    else:
        args = []
    if (
        isinstance(entrypoint, yaml.ScalarNode)
        and entrypoint.tag != "tag:yaml.org,2002:null"
    ):
        try:
            entry = shlex.split(entrypoint.value, comments=True)
        except ValueError:
            return None
    elif isinstance(entrypoint, yaml.SequenceNode):
        entry = []
        for item in entrypoint.value:
            value = yaml_scalar(item)
            if value is None:
                return None
            entry.append(value)
    else:
        entry = []
    args = entry + args
    if not args or args[0] not in {"sh", "/bin/sh", "bash", "/bin/bash"}:
        return None
    index = 1
    if args[0] in {"bash", "/bin/bash"}:
        options = {"--noprofile", "--norc", "--posix", "--login", "--restricted"}
        while index < len(args) and args[index] in options:
            index += 1
        while index < len(args) and re.fullmatch(r"-[eux]+", args[index]):
            index += 1
    if index + 1 < len(args) and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", args[index]):
        return args[index + 1]
    return None


def shell_settings(path: str, source: str) -> Counter[Site]:
    """Count literal assignments at shell command and export positions."""
    sites: Counter[Site] = Counter()
    code = mask_shell(source)
    literal = r"(?:\"([^\"\n]*)\"|'([^'\n]*)'|([^\s,'\";}}]+))"
    declaration = r"(?:declare|typeset|local)\s+-(?:x|rx|xr|gx|xg)\s+"
    option = (
        r"(?:-i|--ignore-environment|-u\s+[A-Za-z_]\w*|"
        r"--unset(?:=|\s+)[A-Za-z_]\w*)"
    )
    env = rf"env(?:\s+{option})*(?:\s+--)?\s+"
    prefix = rf"\s*(?:(?:export|do|then|else)\s+|{env}|{declaration}|[\w]+=[^\s]*\s+)*"
    for name in CONFIG_NAMES:
        for match in re.finditer(rf"\b{re.escape(name)}=(?!=)" + literal, source):
            start = max(code.rfind(c, 0, match.start()) for c in "\n;&|(){}") + 1
            value = next(group for group in match.groups() if group is not None)
            if (
                code[match.start() : match.start() + len(name)] == name
                and re.fullmatch(prefix, code[start : match.start()])
                and config_enabled(name, value)
            ):
                sites[Site(path, name, "polling-config")] += 1
    return sites


def dotenv_settings(path: str, source: str) -> Counter[Site]:
    """Count literal dotenv assignments at the start of each line."""
    sites: Counter[Site] = Counter()
    literal = r"(?:\"([^\"\n]*)\"|'([^'\n]*)'|([^\s#]*))"
    for name in CONFIG_NAMES:
        for match in re.finditer(
            rf"(?m)^[ \t]*(?:export[ \t]+)?{re.escape(name)}[ \t]*=[ \t]*" + literal,
            source,
        ):
            value = next(group for group in match.groups() if group is not None)
            if config_enabled(name, value):
                sites[Site(path, name, "polling-config")] += 1
    return sites


def yaml_healthcheck(path: str, source: str, node: yaml.Node) -> Counter[Site]:
    """Record a Compose healthcheck using parsed fields and original probe text."""
    fields = yaml_mapping(node)
    probe = fields.get("test")
    if probe is None or (yaml_scalar(fields.get("disable")) or "").lower() == "true":
        return Counter()
    if isinstance(probe, yaml.SequenceNode):
        values = [yaml_scalar(item) for item in probe.value]
        if values == ["NONE"]:
            return Counter()
        if probe.flow_style:
            test = source[probe.start_mark.index : probe.end_mark.index]
        else:
            test = (
                "["
                + ", ".join(
                    source[item.start_mark.index : item.end_mark.index]
                    for item in probe.value
                )
                + "]"
            )
    elif isinstance(probe, yaml.ScalarNode):
        test = source[probe.start_mark.index : probe.end_mark.index]
    else:
        return Counter()
    interval = yaml_scalar(fields.get("interval")) or "30s"
    startup = "".join(
        f";{name}={value}"
        for name in ("start_period", "start_interval")
        if (value := yaml_scalar(fields.get(name))) is not None
    )
    return Counter(
        {Site(path, f"healthcheck[{interval}{startup};{test}]", "healthcheck"): 1}
    )


def workflow_healthcheck(
    path: str, job: str, service: str, options: str
) -> Site | None:
    """Read literal Docker health flags from a workflow service options string."""
    if "${{" in options:
        return None
    try:
        args = shlex.split(options)
    except ValueError:
        return None
    names = {"cmd", "interval", "timeout", "retries", "start-period", "start-interval"}
    found: dict[str, str] = {}
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--no-healthcheck":
            return None
        name, equals, value = arg.partition("=")
        if name.startswith("--health-") and name.removeprefix("--health-") in names:
            if not equals:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            found[name.removeprefix("--health-")] = value
        elif not (arg.startswith("--") and equals):
            return None
        index += 1
    if not found.get("cmd"):
        return None
    extra = "".join(
        f";{name.replace('-', '_')}={found[name]}"
        for name in ("timeout", "retries", "start-period", "start-interval")
        if name in found
    )
    symbol = (
        f"service-healthcheck[{job}.{service};{found.get('interval', '30s')};"
        f"{found['cmd']}{extra}]"
    )
    return Site(path, symbol, "healthcheck")


def yaml_sites(path: str, source: str) -> Counter[Site]:
    """Scan safely composed YAML nodes and stop recursive aliases at their path."""
    # A cron trigger alone does not prove polling; inspect the job's reads.
    sites: Counter[Site] = Counter()
    compose = bool(re.search(r"(?:^|/)(?:docker-)?compose[^/]*\.ya?ml$", path))

    def script(value: str, shell: str) -> None:
        """Scan a literal workflow or Compose script using its selected language."""
        value = re.sub(r"\$\{\{.*?\}\}", "__GE_DYNAMIC__", value, flags=re.S)
        if shell in {"python", "python3"}:
            try:
                sites.update(scan_python(path, value).sites)
            except SyntaxError:
                return
        elif shell in {"", "sh", "bash"}:
            sites.update(shell_sites(path, value))
            sites.update(shell_settings(path, value))

    def walk(
        node: yaml.Node,
        parents: frozenset[int],
        in_env: bool = False,
    ) -> None:
        """Visit every occurrence while refusing a cycle through the current path."""
        if id(node) in parents:
            return
        parents = parents | {id(node)}
        if isinstance(node, yaml.SequenceNode):
            for item in node.value:
                if in_env and isinstance(item, yaml.ScalarNode) and "=" in item.value:
                    name, value = item.value.split("=", 1)
                    if name in CONFIG_NAMES and config_enabled(name, value):
                        sites[Site(path, name, "polling-config")] += 1
                else:
                    walk(item, parents, in_env)
            return
        fields = yaml_mapping(node)
        if not fields:
            return
        if in_env:
            name, value = (
                yaml_scalar(fields.get("name")),
                yaml_scalar(fields.get("value")),
            )
            if (
                name in CONFIG_NAMES
                and value is not None
                and config_enabled(name, value)
            ):
                sites[Site(path, name, "polling-config")] += 1
        for name in CONFIG_NAMES:
            value = yaml_scalar(fields.get(name))
            if value is not None and config_enabled(name, value):
                sites[Site(path, name, "polling-config")] += 1
        for key, child in fields.items():
            if key not in {"run", "command", "healthcheck"}:
                walk(child, parents, key in {"env", "environment"})

    def default_shell(fields: dict[str, yaml.Node], inherited: str = "") -> str:
        """Read literal workflow defaults at the workflow or job level."""
        defaults = yaml_mapping(fields["defaults"]) if "defaults" in fields else {}
        run = yaml_mapping(defaults["run"]) if "run" in defaults else {}
        return yaml_scalar(run.get("shell")) or inherited

    def steps(node: yaml.Node | None, inherited: str = "") -> None:
        """Scan literal commands in an executable sequence of action steps."""
        if not isinstance(node, yaml.SequenceNode):
            return
        for item in node.value:
            fields = yaml_mapping(item)
            run = yaml_scalar(fields.get("run"))
            if run is not None:
                script(run, yaml_scalar(fields.get("shell")) or inherited)

    for document in yaml.compose_all(source, Loader=yaml.SafeLoader):
        if document is None:
            continue
        root = yaml_mapping(document)
        if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path):
            jobs = yaml_mapping(root["jobs"]) if "jobs" in root else {}
            for job_name, job in jobs.items():
                fields = yaml_mapping(job)
                steps(fields.get("steps"), default_shell(fields, default_shell(root)))
                workflow_services = (
                    yaml_mapping(fields["services"]) if "services" in fields else {}
                )
                for service_name, service in workflow_services.items():
                    options = yaml_scalar(yaml_mapping(service).get("options"))
                    if options is not None and (
                        site := workflow_healthcheck(
                            path, job_name, service_name, options
                        )
                    ):
                        sites[site] += 1
        elif Path(path).name in {"action.yml", "action.yaml"} and "runs" in root:
            runs = yaml_mapping(root["runs"])
            if yaml_scalar(runs.get("using")) == "composite":
                steps(runs.get("steps"))
        services = root.get("services") if compose else None
        if isinstance(services, yaml.MappingNode):
            for service in yaml_mapping(services).values():
                fields = yaml_mapping(service)
                command = yaml_command(fields.get("command"), fields.get("entrypoint"))
                if command is not None:
                    script(command, "")
                if "healthcheck" in fields:
                    sites.update(yaml_healthcheck(path, source, fields["healthcheck"]))
                for name in ("post_start", "pre_stop", "pre_start"):
                    hooks = fields.get(name)
                    if isinstance(hooks, yaml.SequenceNode):
                        for hook in hooks.value:
                            # Compose executes hook argv directly, without a shell.
                            command = yaml_command(
                                yaml_mapping(hook).get("command"), None
                            )
                            if command is not None:
                                script(command, "")
                walk(service, frozenset({id(document), id(services)}))
        else:
            walk(document, frozenset())
    return sites


def deployment_sites(path: str, source: str) -> Counter[Site]:
    """Record systemd repeating timers with their declared cadence."""
    sites: Counter[Site] = Counter()
    if path.endswith(".timer"):
        in_timer = False
        directives = (
            "OnActiveSec|OnBootSec|OnStartupSec|"
            "OnUnitActiveSec|OnUnitInactiveSec|OnCalendar"
        )
        source = re.sub(r"[ \t]*\\\n[ \t]*", " ", source)
        for line in source.splitlines():
            if line.strip().startswith("["):
                in_timer = line.strip() == "[Timer]"
            match = re.fullmatch(rf"\s*({directives})\s*=\s*([^#;]*?)\s*", line)
            if not in_timer or not match:
                continue
            name, value = match.groups()
            if not value:
                sites.clear()
            elif name in {"OnUnitActiveSec", "OnUnitInactiveSec", "OnCalendar"}:
                # A fully literal date and time has only one calendar occurrence.
                if name == "OnCalendar" and re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?"
                    r"(?:\s+[A-Za-z][A-Za-z0-9_+.-]*(?:/[A-Za-z0-9_+.-]+)*)?",
                    value,
                ):
                    continue
                sites[Site(path, f"{name}[{value}]", "schedule")] += 1

    return sites


def terraform_sites(path: str, source: str) -> Counter[Site]:
    """Count Cloud Scheduler resources by name and declared cadence."""
    # Time zones change execution, but cron-only identities require manual review.
    sites: Counter[Site] = Counter()
    code = configuration_source(source, suffix=".tf")
    code = re.sub(r'"(?:\\.|[^"\\\n])*"', lambda m: " " * len(m[0]), code)
    heredoc = r"<<-?([A-Za-z_][\w-]*)[^\n]*\n([\s\S]*?^\s*\1\s*$)"
    for match in re.finditer(heredoc, source, re.M):
        if code[match.start() : match.start() + 2] == "<<":
            start, end = match.span(2)
            code = code[:start] + re.sub(r"[^\n]", " ", code[start:end]) + code[end:]
    for resource in re.finditer(
        r'\bresource\s+"google_cloud_scheduler_job"\s+"([\w-]+)"\s*\{', source
    ):
        if code[resource.start() : resource.start() + len("resource")] != "resource":
            continue
        end = closing(code, resource.end() - 1, "{", "}")
        body = source[resource.end() : end]
        pattern = (
            r"\bschedule\s*=\s*(<<(-?)([A-Za-z_][\w-]*)\s*\n"
            r'([\s\S]*?)^\s*\3\s*$|"[^"\n]*"|[^\n#}]+)'
        )
        for cadence in re.finditer(pattern, body, re.M):
            offset = resource.end() + cadence.start()
            if code[offset : offset + len("schedule")] != "schedule":
                continue
            value = cadence[1].strip().strip('"')
            if cadence[3] is not None:
                value = cadence[4].removesuffix("\n")
                if cadence[2] == "-":
                    value = textwrap.dedent(value)
            sites[
                Site(
                    path,
                    f"google_cloud_scheduler_job.{resource[1]}[{value}]",
                    "schedule",
                )
            ] += 1
    return sites


def configuration_source(source: str, *, suffix: str) -> str:
    """Ignore comments while retaining quoted deployment values."""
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


def configuration_sites(
    path: str, source: str, analysis: LexicalAnalysis | None = None
) -> Counter[Site]:
    """Count configuration settings, schedules, and decoded deployment commands.

    Pass this file's batched JavaScript analysis to skip a second parse.
    """
    sites: Counter[Site] = Counter()
    suffix = Path(path).suffix
    name = Path(path).name
    language_suffixes = set(JS_MODES) | {
        ".py",
        ".astro",
        ".toml",
        ".yaml",
        ".yml",
        ".tf",
        ".timer",
        ".sh",
        ".Dockerfile",
    }
    if name == ".env" or (
        name.startswith((".env.", "env.")) and suffix not in language_suffixes
    ):
        return dotenv_settings(path, source)
    if suffix == ".py":
        return sites
    if suffix == ".toml":
        for command in toml_commands(source):
            sites.update(shell_sites(path, command))
            if command != source:
                sites.update(shell_settings(path, command))
    elif suffix in {".yaml", ".yml"}:
        return yaml_sites(path, source)
    elif suffix == ".tf":
        # No tracked .tf uses provisioner commands; decoded HCL remains manual review.
        sites.update(terraform_sites(path, source))
        sites.update(shell_sites(path, source))
    elif suffix == ".timer":
        sites.update(deployment_sites(path, source))
    elif Path(path).name == "Dockerfile" or Path(path).name.endswith(".Dockerfile"):
        source = re.sub(r"\\\s*\n", " ", source)
    mode = JS_MODES.get(suffix)
    if not mode:
        analysis = None
    elif analysis is None:
        analysis = analyze_batch([SourceDocument(path, source, mode)])[0]
    javascript = analysis is not None
    config = (
        analysis.comments_masked
        if analysis
        else configuration_source(source, suffix=suffix)
    )
    if Path(path).name == "Dockerfile" or suffix == ".Dockerfile":
        config = mask_heredocs(config)
        for line in config.splitlines():
            instruction = re.match(
                r"\s*(?:RUN|CMD|ENTRYPOINT)\s+(?!\[)(.*)", line, re.I
            )
            if instruction:
                sites.update(shell_settings(path, instruction[1]))
        config = re.sub(r"(?im)^\s*(?:RUN|CMD|ENTRYPOINT)\s+[^\n]*", "", config)
    elif suffix == ".sh" or (not suffix and Path(path).name != "Makefile"):
        return sites + shell_settings(path, config)
    code = analysis.full_code if analysis else config
    if suffix in {".yaml", ".yml", ".toml", ".tf"}:
        code = mask_configuration_strings(config)
    elif Path(path).name == "Dockerfile" or suffix in {".Dockerfile", ".sh", ""}:
        code = mask_shell(config)
    if Path(path).name == "Dockerfile" or suffix == ".Dockerfile":
        current: Site | None = None
        for match in re.finditer(
            r"(?im)^[ \t]*(FROM|HEALTHCHECK)[ \t]+([^\n]+)", config
        ):
            if not code[match.start() :].lstrip().upper().startswith(match[1].upper()):
                continue
            if match[1].upper() == "FROM":
                if current is not None:
                    sites[current] += 1
                current = None
                continue
            probe = match[2].strip()
            current = None
            if probe.upper() != "NONE":
                cadence = re.search(r"(?:^|\s)--interval=([^\s]+)", probe)
                current = Site(
                    path,
                    f"healthcheck[{cadence[1] if cadence else '30s'};{probe}]",
                    "healthcheck",
                )
        if current is not None:
            sites[current] += 1
    if Path(path).name == "Makefile":
        for name in CONFIG_NAMES:
            for match in re.finditer(
                rf"(?m)^[ \t]*export[ \t]+{re.escape(name)}[ \t]*\?=[ \t]*([^\s#]+)",
                config,
            ):
                if config_enabled(name, match[1]):
                    sites[Site(path, name, "polling-config")] += 1
    # Setting identities aggregate counts, so value-only edits need manual review.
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
                rf"\bprocess\.env(?:\.{re.escape(name)}|\[['\"]{re.escape(name)}['\"]\])\s*(?:\|\||\?\?)=\s*"
                + literal,
                config,
            ):
                value = next(group for group in match.groups() if group is not None)
                if code[
                    match.start() : match.start() + len("process.env")
                ] == "process.env" and config_enabled(name, value):
                    sites[Site(path, name, "polling-config")] += 1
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
