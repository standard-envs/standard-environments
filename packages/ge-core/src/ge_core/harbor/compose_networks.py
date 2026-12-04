"""Keep task Compose on guarded bridges, off host namespaces and bind mounts."""

import ipaddress
import re
import tomllib
from dataclasses import dataclass
from datetime import date
from typing import Any, cast

import yaml
from harbor.models.task.config import NetworkMode, TaskConfig
from harbor.models.task.paths import TaskPaths
from harbor.models.task.verifier_mode import (
    resolve_step_verifier_mode,
    resolve_task_verifier_mode,
    resolve_verifier_environment_definition,
)
from harbor.models.trial.config import AgentConfig, EnvironmentConfig, VerifierConfig
from harbor.trial.network_policy import resolve_trial_network_plan
from harbor.utils.path_safety import validate_input_tree

from ge_core.harbor.task_instruction import declared_step_names, is_step_name
from ge_core.task_tree import TaskPath


@dataclass(frozen=True, eq=False)
class _ComposeTag:
    value: Any
    reset: bool


#: Keys and values one file may spell out: parsing stops there, before any is built
#: (the largest published file spells about 500).
_MAX_PARSED_NODES = 50_000


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that stops at `_MAX_PARSED_NODES`."""

    parsed_nodes = 0
    merged_pairs = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        """Count each node as it is composed, and stop past the limit."""
        self.parsed_nodes += 1
        if self.parsed_nodes > _MAX_PARSED_NODES:
            raise ValueError(
                f"task Compose holds more than {_MAX_PARSED_NODES} YAML nodes"
            )
        return super().compose_node(parent, index)

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        """Charge each map at its size once flattened. PyYAML flattens a `<<` source
        through this method just before it copies it, so every copy is paid for."""
        super().flatten_mapping(node)
        self.merged_pairs += len(node.value)
        if self.merged_pairs > _MAX_PARSED_NODES:
            raise ValueError(
                f"task Compose merges more than {_MAX_PARSED_NODES} YAML pairs"
            )


def _compose_tag(loader: yaml.SafeLoader, node: yaml.Node) -> _ComposeTag:
    if isinstance(node, yaml.MappingNode):
        value = loader.construct_mapping(node, deep=True)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        assert isinstance(node, yaml.ScalarNode)
        tag = loader.resolve(yaml.ScalarNode, node.value, (node.style is None, False))
        value = loader.construct_object(yaml.ScalarNode(tag, node.value), deep=True)
    return _ComposeTag(value, reset=node.tag == "!reset")


for _tag in ("!reset", "!override"):
    _ComposeLoader.add_constructor(_tag, _compose_tag)


def _plain(value: Any, *, apply_resets: bool) -> Any:
    active: set[int] = set()
    memo: dict[tuple[int, bool], Any] = {}

    def visit(item: Any, resets: bool) -> Any:
        if not isinstance(item, (_ComposeTag, dict, list)):
            # Bytes, sets and pairs (`!!binary`, `!!set`, `!!omap`) are not Compose
            # types, and the size caps below count only what Compose can hold.
            if item is None or isinstance(item, (str, int, float, date)):
                return item
            raise ValueError("task Compose holds a value Compose has no type for")
        identity, key = id(item), (id(item), resets)
        if identity in active or len(active) >= 128:
            raise ValueError("task Compose aliases must be acyclic and bounded")
        if key in memo:
            return memo[key]
        active.add(identity)
        try:
            result: Any
            if isinstance(item, _ComposeTag):
                result = None if resets and item.reset else visit(item.value, resets)
            elif isinstance(item, dict):
                result = {}
                for name, child in item.items():
                    plain_name = visit(name, False)
                    if isinstance(plain_name, (dict, list)):
                        raise ValueError("task Compose keys must be scalar")
                    if not (resets and isinstance(child, _ComposeTag) and child.reset):
                        result[plain_name] = visit(child, resets)
            else:
                result = [visit(child, resets) for child in item]
        finally:
            active.remove(identity)
        memo[key] = result
        return result

    return visit(value, apply_resets)


#: Nodes a file may hold once its aliases are expanded: every check below scans the
#: expanded tree, and the largest published file holds 260 (census of 2026-10-02).
_MAX_EXPANDED_NODES = 20_000
#: Characters it may hold expanded: the 2 MiB file cap, so only aliases exceed it.
_MAX_EXPANDED_CHARS = 2 * 1024 * 1024


def _expanded_size(document: Any) -> tuple[int, int]:
    """The nodes and string characters *document* holds with every alias expanded,
    in one pass over its distinct nodes (`_plain` bounded depth, refused cycles)."""
    sizes: dict[int, tuple[int, int]] = {}

    def size(item: Any) -> tuple[int, int]:
        if not isinstance(item, (dict, list)):
            return 1, len(item) if isinstance(item, str) else 0
        if id(item) not in sizes:
            keys = item if isinstance(item, dict) else ()
            values = [size(child) for child in _values(item)]
            sizes[id(item)] = (
                1 + sum(nodes for nodes, _ in values),
                sum(len(str(key)) for key in keys) + sum(chars for _, chars in values),
            )
        return sizes[id(item)]

    return size(document)


def _values(item: dict[Any, Any] | list[Any]) -> list[Any]:
    """A list's items, or a map's values."""
    return list(item.values()) if isinstance(item, dict) else item


# 456: what a task may set, from a census of every admitted task's Compose file.
# A key that is no row here is refused, so a new host-control option is closed.
_TOP_LEVEL_KEYS = frozenset({"services", "volumes", "networks", "name", "version"})
_SERVICE_KEYS = frozenset(
    {
        "build", "command", "container_name", "cpus", "depends_on", "deploy",
        "entrypoint",
        "env_file", "environment", "expose", "healthcheck", "hostname", "image",
        "init", "labels", "mem_limit", "mem_reservation", "networks", "pids_limit",
        "platform", "ports", "pull_policy", "restart",
        "shm_size", "stdin_open", "stop_grace_period", "stop_signal", "tmpfs", "tty",
        "user", "volumes", "working_dir",
        # Checked by value below: networking, then keys that only narrow a container.
        "network_mode", "extra_hosts", "cap_add", "cap_drop", "read_only",
        "security_opt",
    }
)  # fmt: skip
_BUILD_KEYS = frozenset({"context", "dockerfile", "args", "target"})
_RESOURCE_KEYS = frozenset({"cpus", "memory", "pids"})

#: What a network definition may set and stay a fresh Compose bridge under DOCKER-USER;
#: no `name`, because Compose joins any existing network so named, `host` included.
_NETWORK_KEYS = frozenset({"internal", "driver", "attachable", "labels"})
#: What a service's attachment may set: `ipv4_address` or `link_local_ips` may not.
_ATTACHMENT_KEYS = frozenset({"aliases"})
#: Docker default capabilities plus task-owned firewall administration.
_TASK_CAPABILITIES = frozenset(
    {
        "AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "MKNOD",
        "NET_BIND_SERVICE", "NET_RAW", "SETFCAP", "SETGID", "SETPCAP", "SETUID",
        "SYS_CHROOT", "NET_ADMIN",
    }
)  # fmt: skip
#: Privileged verifier host and shared-cloud authority are documented in TM-27.
_VERIFIER_SERVICE_KEYS = frozenset({"privileged", "cgroup", "ulimits"})
#: What `[metadata.ge] privileged_environment = true` opens in its agent environment:
#: boolean `privileged` or `runtime: sysbox-runc`; never cgroup, limits, devices, paths.
_PRIVILEGED_ENVIRONMENT_KEYS = frozenset({"privileged", "runtime"})
_AGENT_ENVIRONMENT = "environment"
_NO_NEW_PRIVILEGES = frozenset(
    {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}
)
#: What Docker refuses on a container that joins another's network namespace.
_JOINED_NAMESPACE_KEYS = ("ports", "expose", "hostname", "extra_hosts")
#: Harbor's egress sidecar; Compose merges a same-named task service into it.
_HARBOR_SIDECAR = "harbor-docker-egress-control-sidecar"
_HOST_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_METADATA_HOSTS = frozenset({"metadata", "metadata.google.internal"})
#: GCP's IPv6 metadata address; the IPv4 one is link-local and refused as such.
_METADATA_IPV6 = ipaddress.ip_address("fd20:ce::254")

_VARIABLE_OR_COLON = re.compile(r"\$\{[^{}]*\}|:")
#: Log and artifact folders the platform mounts by variable; a whole source only.
_PLATFORM_PATHS = re.compile(
    r"^\$\{HOST_(?:AGENT_LOGS|VERIFIER_LOGS|ARTIFACTS)_PATH\}$"
)
# Harbor substitutes this to the task's own environment directory before
# `docker compose` runs, so a source under it can never reach outside the task.
_CONTEXT_DIR = re.compile(r"^\$\{CONTEXT_DIR(?::?-[^}]*)?\}(?=/|$)")


def _bind_source(entry: Any) -> str | None:
    """Return a volumes entry's host-side source, or None if it isn't a bind mount."""
    source: str | None
    if isinstance(entry, str):
        # The first colon outside `${...}`: real sources read `${CONTEXT_DIR:-.}/data`.
        spans = _VARIABLE_OR_COLON.finditer(entry)
        split = next((span for span in spans if span.group() == ":"), None)
        if split is None:
            return None  # single-path short syntax names an anonymous volume
        source = entry[: split.start()]
    elif isinstance(entry, dict):
        # `type` is the task's word, so the source decides, as in the short syntax.
        source = entry.get("source")
        if not isinstance(source, str):
            return None
    else:
        return None
    # No separator, variable, dot or tilde: a named volume reference.
    named = "/" not in source and "$" not in source
    return None if named and not source.startswith((".", "~")) else source


def _escapes_task_directory(source: str, directory: TaskPath) -> bool:
    """Whether a Compose bind source reaches outside *directory*."""
    if _PLATFORM_PATHS.fullmatch(source):
        return False
    match = _CONTEXT_DIR.match(source)
    relative = source[match.end() :] if match else source
    if "$" in relative:
        return True  # an unresolved substitution we cannot prove stays inside
    if match is None and (relative.startswith("/") or relative.startswith("~")):
        return True  # an absolute host path or the host user's home directory
    candidate = (directory / relative.lstrip("/")).resolve()
    return not candidate.is_relative_to(directory.resolve())


def _refuse(what: str) -> ValueError:
    return ValueError(f"task Compose {what}")


def _listed(value: Any) -> list[Any]:
    """A Compose field that takes one item or a list of them, as a list."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _paths_in(service: dict[str, Any]) -> list[tuple[str, str]]:
    """Every host-side path a service names outside `volumes`: env files and builds."""
    found: list[tuple[str, str]] = []
    for item in _listed(service.get("env_file")):
        value = item.get("path") if isinstance(item, dict) else item
        found.append(("env_file", str(value)))
    build = service.get("build")
    if isinstance(build, str):
        found.append(("build", build))
    elif isinstance(build, dict):
        context = str(build.get("context", "."))
        found.append(("build", context))
        # Compose reads a Dockerfile relative to its context, or at an absolute path.
        dockerfile = str(build.get("dockerfile", ""))
        rooted = dockerfile.startswith(("/", "~", "$"))
        found.append(("build", dockerfile if rooted else f"{context}/{dockerfile}"))
    return found


def _check_service_shape(
    name: str,
    service: dict[str, Any],
    *,
    dedicated_verifier: bool,
    privileged_environment: bool = False,
) -> None:
    """Check service keys against the resolved environment's execution policy."""
    # Review (PR 1685) asked for one role value over two flags. Kept: they never both
    # hold, since dedicated_verifier_phases names only tests folders and the opt-in
    # only environment/, and a role value would change every caller for no new case.
    allowed = _SERVICE_KEYS | (
        _VERIFIER_SERVICE_KEYS
        if dedicated_verifier
        else _PRIVILEGED_ENVIRONMENT_KEYS
        if privileged_environment
        else set()
    )
    for key in service:
        if key not in allowed and not str(key).startswith("x-"):
            raise _refuse(f"key {key!r} on service {name!r} is not permitted")
    if "privileged" in service and not isinstance(service["privileged"], bool):
        raise _refuse(f"privileged on service {name!r} must be boolean")
    if "runtime" in service and service["runtime"] != "sysbox-runc":
        raise _refuse(f"runtime on service {name!r} may only be sysbox-runc")
    if "runtime" in service and service.get("privileged") is True:
        raise _refuse(
            f"service {name!r} sets runtime: sysbox-runc in place of privileged: true"
        )
    if dedicated_verifier:
        _check_verifier_settings(name, service)
    build = service.get("build")
    if isinstance(build, dict) and not set(build) <= _BUILD_KEYS:
        raise _refuse(f"build on service {name!r} may set only {sorted(_BUILD_KEYS)}")
    deploy = service.get("deploy")
    if deploy is None:
        return
    resources = deploy.get("resources") if isinstance(deploy, dict) else None
    sized = isinstance(resources, dict) and all(
        isinstance(block, dict) and set(block) <= _RESOURCE_KEYS
        for block in resources.values()
    )
    if not isinstance(deploy, dict) or set(deploy) != {"resources"} or not sized:
        raise _refuse(f"deploy on service {name!r} may only size cpus, memory and pids")


def _check_verifier_settings(name: str, service: dict[str, Any]) -> None:
    """Admit typed verifier sandbox flags and stack limits used by judge runtimes."""
    if "cgroup" in service and service["cgroup"] != "host":
        raise _refuse(f"cgroup on service {name!r} must be host")
    if "ulimits" not in service:
        return
    limits = service["ulimits"]
    if not isinstance(limits, dict) or set(limits) != {"stack"}:
        raise _refuse(f"ulimits on service {name!r} may set only stack")
    stack = limits["stack"]
    values = list(stack.values()) if isinstance(stack, dict) else [stack]
    valid = not isinstance(stack, dict) or set(stack) == {"soft", "hard"}
    if not valid or not all(type(value) is int and value >= -1 for value in values):
        raise _refuse(f"stack ulimits on service {name!r} must be integer limits")
    if (
        isinstance(stack, dict)
        and stack["hard"] != -1
        and (stack["soft"] == -1 or stack["soft"] > stack["hard"])
    ):
        raise _refuse(f"stack soft ulimit on service {name!r} exceeds hard")


def _check_network(name: Any, config: Any) -> None:
    """Refuse a network definition that is not a plain Compose-made bridge."""
    if config is None:
        return
    if not isinstance(config, dict) or not set(config) <= _NETWORK_KEYS:
        raise _refuse(f"network {name!r} may set only {sorted(_NETWORK_KEYS)}")
    flags = (config.get("internal", False), config.get("attachable", False))
    if config.get("driver", "bridge") != "bridge" or not all(
        isinstance(flag, bool) for flag in flags
    ):
        raise _refuse(f"network {name!r} must be a bridge with boolean flags")
    # Review (Codex, PR 659) asked for each label entry to be checked. Not done:
    # labels reach no host control, Compose refuses a malformed entry at load, and
    # no published file labels a network; service labels are unchecked the same way.
    if not isinstance(config.get("labels", {}), (dict, list)):
        raise _refuse(f"network {name!r} labels must be a map or list")


def _check_service_network(
    name: str, service: dict[str, Any], services: dict[str, Any]
) -> None:
    """Refuse a network_mode or attachment that leaves the file's own bridges."""
    mode = service.get("network_mode")
    if mode is not None and mode != "none":
        sibling = mode.removeprefix("service:") if isinstance(mode, str) else None
        # A sibling's namespace sits on this file's bridges, so the guard holds.
        if sibling in (None, mode, name) or sibling not in services:
            raise _refuse(
                f"network_mode {mode!r} on service {name!r} is not permitted: "
                "only none or service:<another service in this file>"
            )
        # Docker gives a joined namespace no ports, hostname or hosts of its own.
        for key in _JOINED_NAMESPACE_KEYS:
            if service.get(key) is not None:
                raise _refuse(
                    f"{key} on service {name!r} cannot be set beside "
                    f"network_mode {mode!r}"
                )
    attached = service.get("networks")
    if mode is not None and attached is not None:
        raise _refuse(f"service {name!r} sets both network_mode and networks")
    if attached is None or (
        isinstance(attached, list) and all(isinstance(n, str) for n in attached)
    ):
        return
    if isinstance(attached, dict) and all(
        isinstance(network, str) and _plain_attachment(options)
        for network, options in attached.items()
    ):
        return
    raise _refuse(f"network attachments on service {name!r} may set only aliases")


def _check_namespace_chains(services: dict[str, Any]) -> None:
    """Refuse network_mode service: links that loop; Compose would never start them.
    Each service is read once, so a long chain costs its length, not its square."""
    settled: set[str] = set()
    for start in services:
        walk: dict[str, None] = {}
        name = start
        while name not in settled:
            if name in walk:
                raise _refuse(
                    f"network_mode on service {start!r} loops back to {name!r}"
                )
            walk[name] = None
            mode = services[name].get("network_mode")
            if not isinstance(mode, str) or not mode.startswith("service:"):
                break
            name = mode.removeprefix("service:")
        settled.update(walk)


def _plain_attachment(options: Any) -> bool:
    """Whether a service's attachment sets nothing but a list of aliases."""
    if options is None:
        return True
    aliases = options.get("aliases", []) if isinstance(options, dict) else None
    return (
        isinstance(options, dict)
        and set(options) <= _ATTACHMENT_KEYS
        and isinstance(aliases, list)
        and all(isinstance(alias, str) for alias in aliases)
    )


def _host_entries(value: Any) -> list[tuple[str, Any]]:
    """extra_hosts as (host, address) pairs, from its list or map spelling."""
    if isinstance(value, dict):
        # A host with no address still yields a pair, so it is refused, not skipped.
        return [
            (str(host), item)
            for host, addresses in value.items()
            for item in _listed(addresses) or [None]
        ]
    pairs = []
    for entry in _listed(value):
        text = str(entry)
        host, _, address = text.partition("=" if "=" in text else ":")
        pairs.append((host, address))
    return pairs


def _check_extra_hosts(name: str, value: Any) -> None:
    """Refuse a host entry naming the metadata server or any link-local address."""
    for host, address in _host_entries(value):
        try:
            ip = ipaddress.ip_address(str(address).strip().strip("[]"))
        except ValueError:
            raise _refuse(
                f"extra_hosts on service {name!r} must map {host!r} to an address"
            ) from None
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        # Docker writes the host into /etc/hosts as given, line breaks included.
        if not _HOST_NAME.fullmatch(host):
            raise _refuse(
                f"extra_hosts on service {name!r} names {host!r}, which is not a "
                "plain hostname"
            )
        metadata = host.rstrip(".").lower() in _METADATA_HOSTS
        if metadata or ip.is_link_local or ip == _METADATA_IPV6:
            raise _refuse(
                f"extra_hosts on service {name!r} may not name the metadata "
                f"server or a link-local address: {host}={ip}"
            )


def _check_narrowing(name: str, service: dict[str, Any]) -> None:
    """Admit task capabilities and options that otherwise narrow a container."""
    for cap in _listed(service.get("cap_add")):
        if str(cap).upper().removeprefix("CAP_") not in _TASK_CAPABILITIES:
            raise _refuse(f"cap_add {cap!r} on service {name!r} is not permitted")
    for option in _listed(service.get("security_opt")):
        if not isinstance(option, str) or option not in _NO_NEW_PRIVILEGES:
            raise _refuse(
                f"security_opt {option!r} on service {name!r} is not permitted"
            )
    # Review (Codex, PR 659) asked for cap_drop names to be checked against the
    # kernel's list. Not done: a drop can only narrow, Docker refuses an unknown
    # name at create, and a list kept here would refuse each capability the kernel
    # adds (BPF, PERFMON and CHECKPOINT_RESTORE arrived in 5.8 and 5.9).
    drops = _listed(service.get("cap_drop"))
    if not all(isinstance(cap, str) for cap in drops) or not isinstance(
        service.get("read_only", False), bool
    ):
        raise _refuse(f"cap_drop or read_only on service {name!r} is malformed")


class _VerifierPaths:
    """Give Harbor's definition resolver filesystem and stored-manifest paths."""

    def __init__(self, root: TaskPath) -> None:
        """Keep the task tree without converting its paths to local filesystem paths."""
        self.root = root
        # Harbor builds its `.harborignore` filter from this; `validate_input_tree`
        # below never calls that filter, so a stored tree needs no host path.
        self.task_dir = root.as_posix()
        self.environment_dir = root / "environment"
        self.tests_dir = root / "tests"

    def step_tests_dir(self, name: str) -> TaskPath:
        """The declared step's dedicated verifier directory."""
        return self.root / "steps" / name / "tests"

    def validate_input_tree(self, path: TaskPath, *, exclude: Any = None) -> None:
        """Harbor's path safety check for either kind of task tree, with no
        `.harborignore` exclusions: a stored tree has no host path to match them on."""
        validate_input_tree(path, self.root)


def dedicated_verifier_phases(root: TaskPath) -> set[str]:
    """Directories Harbor resolves as dedicated verifiers, excluding agent fallback."""
    # Review 4404991848: resolver refusal paths differ; ManifestTree caches TOML
    # bytes, and no parsing bottleneck was measured to justify this refactor.
    try:
        raw = tomllib.loads((root / "task.toml").read_text())
        if not all(map(is_step_name, declared_step_names(raw))):
            return set()
        task = TaskConfig.model_validate(raw)
    except (OSError, ValueError):
        # Review (Gitar, PR 1256): tolerant catalog parsing grants no verifier
        # privilege for invalid Harbor config; resolver path-safety ValueErrors
        # below still propagate to the bundle admission wrapper.
        return set()
    paths = cast(TaskPaths, _VerifierPaths(root))
    phases: set[str] = set()
    for step in task.steps or [None]:
        definition = resolve_verifier_environment_definition(task, paths, step)
        if definition is not None and definition.bundled_tests:
            phases.add(definition.directory.relative_to(root).as_posix())
    return phases


def privileged_environment_unlocked(
    root: TaskPath, phase: str, *, egress_controlled: bool
) -> bool:
    """Whether *phase* is an agent environment opted into privileged or Sysbox services
    (a privileged one controls its VM and grader, TM-27); restricted egress refuses."""
    if phase != _AGENT_ENVIRONMENT:
        return False
    try:
        raw = tomllib.loads((root / "task.toml").read_text())
    except (OSError, ValueError):
        return False  # an unreadable task.toml is the parser's refusal, not this one
    metadata = raw.get("metadata")
    ge = metadata.get("ge") if isinstance(metadata, dict) else None
    opted = ge.get("privileged_environment", False) if isinstance(ge, dict) else False
    if not isinstance(opted, bool):
        raise ValueError("metadata.ge.privileged_environment must be true or false")
    if opted and egress_controlled:
        raise ValueError(
            "metadata.ge.privileged_environment needs a wholly public agent network: "
            "a privileged service can change the egress sidecar firewall"
        )
    return opted


def egress_controlled_phases(root: TaskPath) -> set[str]:
    """Phase directories Harbor starts with its egress sidecar (a baseline or phase not
    public); a separate verifier counts under the directory Harbor resolves for it."""
    try:
        raw = tomllib.loads((root / "task.toml").read_text())
        if not all(map(is_step_name, declared_step_names(raw))):
            return set()  # a malformed step list, as below
        task = TaskConfig.model_validate(raw)
    except (OSError, ValueError):
        return set()  # an unreadable task.toml is the parser's refusal, not this one
    paths = cast(TaskPaths, _VerifierPaths(root))
    phases: set[str] = set()
    for step in task.steps or [None]:
        mode = (
            resolve_task_verifier_mode(task)
            if step is None
            else resolve_step_verifier_mode(task, step)
        )
        plan = resolve_trial_network_plan(
            task,
            AgentConfig(),
            EnvironmentConfig(),
            VerifierConfig(),
            step,
            verifier_mode=mode,
        )
        separate = plan.verifier_env_baseline is not None
        agent = [plan.agent_env_baseline, plan.agent_phase]
        verifier = [plan.verifier_env_baseline, plan.verifier_phase]
        definition = (
            resolve_verifier_environment_definition(task, paths, step)
            if separate
            else None
        )
        tests = definition.directory.relative_to(root).as_posix() if definition else ""
        for phase, policies in (
            ("environment", agent if separate else [*agent, plan.verifier_phase]),
            (tests, verifier if separate else []),
        ):
            if any(
                p and (p.network_mode != NetworkMode.PUBLIC or bool(p.blocked_hosts))
                for p in policies
            ):
                phases.add(phase)
    return phases


def _egress_namespace_services(services: dict[str, Any]) -> set[str]:
    """Follow Harbor's sidecar selection and task-owned service namespace links."""
    protected = {
        name: "network_mode" not in service
        and (name == "main" or "networks" not in service)
        for name, service in services.items()
        if not str(service.get("network_mode", "")).startswith("service:")
    }
    for start in services:
        walk: list[str] = []
        name = start
        while name not in protected:
            walk.append(name)
            name = services[name]["network_mode"].removeprefix("service:")
        controlled = protected[name]
        for name in walk:
            protected[name] = controlled
    return {name for name, controlled in protected.items() if controlled}


def _check_egress_sidecar(services: dict[str, Any]) -> None:
    """Refuse task authority over Harbor's firewall and incompatible joined options."""
    protected = _egress_namespace_services(services)
    for name, service in services.items():
        if service.get("privileged") is True:
            raise _refuse(
                f"privileged on service {name!r} can control "
                "the egress sidecar firewall"
            )
        capabilities = {
            str(cap).upper().removeprefix("CAP_")
            for cap in _listed(service.get("cap_add"))
        }
        forbidden = sorted(capabilities & {"NET_ADMIN", "NET_RAW", "ALL"})
        if name in protected and forbidden:
            raise _refuse(
                f"{', '.join(forbidden)} on service {name!r} can control "
                "the egress sidecar firewall"
            )
        # Review (Codex, PR 659) asked for `!reset` networking to count as absent
        # here. Not done: Harbor picks these services with yaml.safe_load, which
        # raises on `!reset`, so no overlay is built for a tagged file, and no
        # published file carries a tag.
        if "network_mode" in service or name not in protected:
            continue
        for key in _JOINED_NAMESPACE_KEYS:
            if service.get(key):
                raise _refuse(
                    f"service {name!r} cannot keep {key} under the egress sidecar, "
                    "which joins it to its own namespace"
                )


def parse_bounded_compose(text: str, *, name: str) -> tuple[Any, dict[str, Any]]:
    """Parse a Compose document under the runtime's YAML expansion limits."""
    try:
        tagged = yaml.load(text, Loader=_ComposeLoader)
        document = _plain(tagged, apply_resets=False)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError(f"invalid task Compose YAML: {name}") from exc
    if not isinstance(document, dict) or "include" in document:
        raise ValueError("task Compose networks require a self-contained service map")
    nodes, chars = _expanded_size(document)
    if nodes > _MAX_EXPANDED_NODES:
        raise _refuse(f"expands past {_MAX_EXPANDED_NODES} nodes through its aliases")
    if chars > _MAX_EXPANDED_CHARS:
        raise _refuse(
            f"expands past {_MAX_EXPANDED_CHARS} characters through its aliases"
        )
    return tagged, document


def resolved_bounded_compose(text: str, *, name: str) -> dict[str, Any]:
    """Read a bounded document with Compose reset tags applied."""
    tagged, _document = parse_bounded_compose(text, name=name)
    resolved = _plain(tagged, apply_resets=True)
    if not isinstance(resolved, dict):
        raise ValueError("task Compose must retain a document map")
    return resolved


class VerifierApprovalRequired(ValueError):
    """A dedicated verifier requests host authority before version approval."""


def _require_verifier_approval(services: dict[str, dict[str, Any]]) -> None:
    """Name the first separate verifier setting that requires version approval."""
    for name, service in services.items():
        host_settings = (
            ("privileged: true", service.get("privileged") is True),
            ("cgroup: host", service.get("cgroup") == "host"),
        )
        for setting, enabled in host_settings:
            if enabled:
                raise VerifierApprovalRequired(
                    f"{setting} on separate verifier service {name!r} "
                    "requires reviewer approval or owner trust for this task version"
                )


def validate_compose_networks(
    path: TaskPath,
    *,
    egress_controlled: bool = False,
    dedicated_verifier: bool = False,
    privileged_environment: bool = False,
    allow_privileged_verifier: bool = True,
) -> dict[str, Any] | None:
    """The Compose file at *path* parsed, after refusing any way off its own bridges."""
    if not path.is_file():
        return None
    tagged, document = parse_bounded_compose(path.read_text(), name=path.name)
    services = document.get("services", {})
    networks = document.get("networks") or {}
    if not isinstance(services, dict) or not isinstance(networks, dict):
        raise ValueError("task Compose services and networks must be maps")
    for name, config in networks.items():
        _check_network(name, config)
    for key in document:
        if key not in _TOP_LEVEL_KEYS and not str(key).startswith("x-"):
            raise _refuse(f"top-level key {key!r} is not permitted")
    # A named volume's options can bind a host path, so only empty ones are allowed.
    volumes = document.get("volumes") or {}
    if not isinstance(volumes, dict) or any(
        v not in (None, {}) for v in volumes.values()
    ):
        raise _refuse("named volumes must be declared without options")
    directory = path.parent
    # Compose reads `.env` beside the file, which could define a platform path variable.
    if (directory / ".env").exists():
        raise _refuse("directory may not ship a .env file")
    if _HARBOR_SIDECAR in services:
        raise _refuse(f"service name {_HARBOR_SIDECAR!r} is reserved for Harbor")
    for name, service in services.items():
        if not isinstance(service, dict) or "extends" in service:
            raise ValueError("task Compose networks cannot resolve extended services")
        _check_service_shape(
            name,
            service,
            dedicated_verifier=dedicated_verifier,
            privileged_environment=privileged_environment,
        )
        _check_service_network(name, service, services)
        _check_extra_hosts(name, service.get("extra_hosts"))
        _check_narrowing(name, service)
        entries = _listed(service.get("volumes"))
        mounts = [("bind mount", _bind_source(entry)) for entry in entries]
        for kind, source in [*mounts, *_paths_in(service)]:
            if source is not None and _escapes_task_directory(source, directory):
                raise _refuse(
                    f"{kind} on service {name!r} escapes its task directory: {source!r}"
                )
    _check_namespace_chains(services)
    if egress_controlled:
        _check_egress_sidecar(services)
    if dedicated_verifier and not allow_privileged_verifier:
        _require_verifier_approval(services)

    resolved = _plain(tagged, apply_resets=True)
    if not isinstance(resolved, dict):
        raise ValueError("task Compose must retain a document map")
    return resolved
