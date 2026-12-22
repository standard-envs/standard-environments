"""The vendor CLIs pinned in `pinned_clis.toml`, and how each runs; stdlib only, since
the image runs this as a script (`install`, `check`) before ge-core is installed."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import IO, Protocol

ROWS_PATH = Path(__file__).with_name("pinned_clis.toml")
CONVERSATION_CLI_DIR = Path("/opt/ge/conversation-clis")
#: Every per-call home is `<root>/ge-cli-*`; the sweep removes only these.
HOME_PREFIX = "ge-cli-"
#: A leftover home older than this belongs to a dead process, not a live call.
STALE_HOME_SECONDS = 600
#: The only parent variables a vendor CLI sees; secrets in the API env stay there.
INHERITED_ENV = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    # Unset on hosts/control-plane; forwards plugin-run's shared read-only caches.
    "COREPACK_HOME",
    "UV_PYTHON_INSTALL_DIR",
)
_DIGEST_LENGTHS = {"sha256": 64, "sha512": 128}
#: A model or effort id: it lands in argv and in `-c key=value`, so never a flag.
_PLAIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*")

#: What a runner row's argv may name beside `{model}` and `{prompt}`: the project it
#: runs, the file its prompt is in, the folder its results go to, and the provider its
#: model is addressed in (`plugin_exec.run_plugin` fills them).
RUNNER_VALUES = ("project", "prompt_file", "run_dir", "provider")

Fetch = Callable[[str, Path], None]


class DigestMismatch(RuntimeError):
    """A downloaded artifact is not the one its row pins."""


class VersionMismatch(RuntimeError):
    """An installed binary does not report the version its row pins."""


class RunsInHome(Protocol):
    """What a per-call home needs from a CLI: its name, sign-in path and env."""

    @property
    def name(self) -> str:
        """The command name, which also names the home."""
        ...

    @property
    def signin_file(self) -> str | None:
        """Where the CLI reads its sign-in under HOME, if it needs one."""
        ...

    @property
    def env(self) -> Mapping[str, str]:
        """Extra environment the CLI runs with."""
        ...


@dataclass(frozen=True, slots=True)
class Artifact:
    """One platform's release: its url, its digest, the binary inside the archive (None
    when the download is the binary itself) and other members it needs beside it."""

    url: str
    digest: str
    member: str | None
    helpers: tuple[str, ...] = ()
    companions: Mapping[str, Artifact] = field(default_factory=dict)
    #: Archive directory to install whole, when the CLI is a package not one file.
    tree: str | None = None


@dataclass(frozen=True, slots=True)
class PluginRun:
    """How a CLI runs one in-app plugin once: where its skills go, its one-shot argv
    (`{prompt}`, `{model}`, `{effort_args}`), and the env name an API key takes."""

    skills_dir: str
    argv: tuple[str, ...]
    effort: tuple[str, ...] = ()
    api_key_env: str | None = None
    proxy_only: bool = False
    signin_env: str | None = None
    #: Globs under HOME for the files the CLI keeps of a run (its sessions); kept whole.
    traces: tuple[str, ...] = ()
    #: The Harbor agent whose post-run step turns one trace into an ATIF trajectory, and
    #: where under that agent's logs it reads the trace from.
    harbor_agent: str | None = None
    harbor_logs: str = ""
    session_argv: tuple[str, ...] = ()
    checkpoint_traces: tuple[str, ...] = ()
    harbor_source: str | None = None
    harbor_filename: str | None = None
    event_trace: str | None = None
    harbor_stream: str | None = None
    #: Set beside the gateway's address and key when the run is routed through it;
    #: `{model}` is the run's model, so background calls stay on it.
    gateway_env: Mapping[str, str] = field(default_factory=dict)
    #: Files under HOME a gateway-routed run needs beside its env, path to text;
    #: `{base_url}` is the gateway's address for the CLI's protocol.
    gateway_files: Mapping[str, str] = field(default_factory=dict)
    #: What the image holds that runs the plugin, as an executable and its leading
    #: arguments, in place of a downloaded vendor binary; empty for a vendor CLI. The
    #: graph runner of a LangGraph project is one: the plugin's skill folder is the
    #: project it runs, and it is given its prompt as a file.
    command: tuple[str, ...] = ()
    #: Files beside the converted trace that Harbor's post-run step also reads (a
    #: LangGraph run's subagents and summary), copied under the trace's own bounds.
    harbor_siblings: tuple[str, ...] = ()
    #: A file one of a plugin's published include folders must hold for this row to
    #: run it, as a graph runner needs its config; None for a vendor CLI.
    project_file: str | None = None
    #: Only an external plugin's runner runs this CLI and installs it, so no image holds
    #: it, its row pins no artifact, and no plugin the app runs is offered it.
    external_only: bool = False
    #: The effort levels a card offers when Harbor's agent takes any string as one.
    efforts: tuple[str, ...] = ()

    def argv_for(
        self,
        *,
        prompt: str,
        model: str,
        effort: str | None,
        values: Mapping[str, str] | None = None,
    ) -> list[str]:
        """The argv after the binary, effort flags dropped when no effort is picked.

        *values* fills the `RUNNER_VALUES` a runner row names; one left unfilled is
        refused, so a row wanting a path the caller has none for fails before it runs.
        """
        for value in (model, effort or "x"):
            if _PLAIN_ID.fullmatch(value) is None:
                raise ValueError(f"{value!r} is not a plain model or effort id")
        given = values or {}
        rendered: list[str] = []
        for part in self.argv:
            if part == "{effort_args}":
                if effort:
                    rendered += [
                        flag.replace("{effort}", effort) for flag in self.effort
                    ]
                continue
            for name in RUNNER_VALUES:
                token = "{" + name + "}"
                if token not in part:
                    continue
                if name not in given:
                    raise ValueError(
                        f"argv names {token}, which this run gave no value"
                    )
                part = part.replace(token, given[name])
            rendered.append(part.replace("{model}", model).replace("{prompt}", prompt))
        return rendered


@dataclass(frozen=True, slots=True)
class PinnedCli:
    """One vendor CLI row: command name, pinned version and per-platform artifacts."""

    name: str
    version: str
    artifacts: Mapping[str, Artifact]
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    #: Where the CLI reads its sign-in under HOME, for CLIs that need one.
    signin_file: str | None = None
    #: Text on stderr meaning the CLI refused the seeded sign-in.
    signin_refusal: str | None = None
    #: Harbor agent this binary is, when the command name and the agent differ.
    harbor_agent: str | None = None
    #: How the CLI runs an in-app plugin; None when it cannot yet.
    run: PluginRun | None = None

    @property
    def is_runner(self) -> bool:
        """Whether the image holds this row's runner, so there is nothing to fetch or
        ask for a version."""
        return self.run is not None and bool(self.run.command)

    @property
    def fetches_nothing(self) -> bool:
        """Whether the row has no download: a runner row or an external runner's CLI."""
        return self.is_runner or (self.run is not None and self.run.external_only)


def _artifact(cli: str, target: str, raw: Mapping[str, object]) -> Artifact:
    """Validate one artifact table; a row that could fetch anything is refused."""
    url, digest = (str(raw.get(key, "")) for key in ("url", "digest"))
    member = None if "member" not in raw else str(raw["member"])
    algo, _, hexdigest = digest.partition(":")
    if not url.startswith("https://"):
        raise ValueError(f"{cli} {target}: artifact url must be https")
    if len(hexdigest) != _DIGEST_LENGTHS.get(algo, -1) or not all(
        c in "0123456789abcdef" for c in hexdigest
    ):
        raise ValueError(f"{cli} {target}: digest must be sha256:<hex> or sha512:<hex>")
    helpers = raw.get("helpers", [])
    if not isinstance(helpers, list) or not all(isinstance(h, str) for h in helpers):
        raise ValueError(f"{cli} {target}: helpers must be a list of members")
    if member is None and helpers:
        raise ValueError(f"{cli} {target}: helpers come from an archive's members")
    for path in (*([] if member is None else [member]), *helpers):
        parts = PurePosixPath(path).parts
        if not path or path.startswith("/") or ".." in parts:
            raise ValueError(
                f"{cli} {target}: member must be a path inside the archive"
            )
    companions = raw.get("companions", {})
    if not isinstance(companions, dict) or any(
        not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name) for name in companions
    ):
        raise ValueError(f"{cli} {target}: companions must have plain command names")
    tree = raw.get("tree")
    if tree is not None and (
        not isinstance(tree, str)
        or PurePosixPath(tree).is_absolute()
        or ".." in PurePosixPath(tree).parts
    ):
        raise ValueError(f"{cli} {target}: tree must be a directory inside the archive")
    if tree and member is None:
        raise ValueError(f"{cli} {target}: a tree names the executable member to link")
    return Artifact(
        url=url,
        digest=digest,
        member=member,
        helpers=tuple(helpers),
        companions={
            name: _artifact(name, target, spec) for name, spec in companions.items()
        },
        tree=None if tree is None else str(tree),
    )


def _gateway_files(cli: str, raw: object) -> dict[str, str]:
    """Check a `[cli.run.gateway_files]` table: each path stays inside HOME."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not all(isinstance(v, str) for v in raw.values()):
        raise ValueError(f"{cli}: run.gateway_files must map paths to text")
    for path in raw:
        parts = PurePosixPath(path)
        if not path or parts.is_absolute() or ".." in parts.parts:
            raise ValueError(f"{cli}: run.gateway_files must stay inside HOME")
    return {str(path): str(text) for path, text in raw.items()}


def _run(cli: str, raw: object) -> PluginRun | None:
    """Check one `[cli.run]` table: skills stay inside HOME, argv takes the prompt."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{cli}: run must be a table")
    skills = PurePosixPath(str(raw.get("skills_dir", "")))
    if not str(skills) or skills.is_absolute() or ".." in skills.parts:
        raise ValueError(f"{cli}: run.skills_dir must stay inside HOME")
    argv = tuple(str(part) for part in raw.get("argv") or ())
    if not any("{prompt}" in part or "{prompt_file}" in part for part in argv):
        raise ValueError(f"{cli}: run.argv must pass the {{prompt}}")
    command = raw.get("command")
    if command is not None and (
        not isinstance(command, list)
        or not command
        or not all(isinstance(word, str) and word for word in command)
    ):
        raise ValueError(f"{cli}: run.command must be a list of words")
    key = raw.get("api_key_env") or raw.get("proxy_key_env")
    for field_name in ("api_key_env", "proxy_key_env", "signin_env"):
        value = raw.get(field_name)
        if value is not None and re.fullmatch(r"[A-Z_][A-Z0-9_]*", str(value)) is None:
            raise ValueError(f"{cli}: run.{field_name} must be an environment name")
    traces = tuple(str(glob) for glob in raw.get("traces") or ())
    checkpoints = tuple(str(glob) for glob in raw.get("checkpoint_traces") or ())
    event_trace = raw.get("event_trace")
    for glob in (*traces, *checkpoints, *([str(event_trace)] if event_trace else [])):
        parts = PurePosixPath(glob)
        if not glob or parts.is_absolute() or ".." in parts.parts:
            raise ValueError(f"{cli}: run.traces must stay inside HOME")
    agent = raw.get("harbor_agent")
    for field_name in ("harbor_source", "harbor_filename", "harbor_stream"):
        if (value := raw.get(field_name)) is not None and (
            not isinstance(value, str)
            or Path(value).name != value
            or value in ("", ".", "..")
        ):
            raise ValueError(f"{cli}: run.{field_name} must be a plain file name")
    siblings = raw.get("harbor_siblings", [])
    if not isinstance(siblings, list) or any(
        not isinstance(name, str) or Path(name).name != name or name in ("", ".", "..")
        for name in siblings
    ):
        raise ValueError(f"{cli}: run.harbor_siblings must be plain file names")
    project_file = raw.get("project_file")
    if project_file is not None and (
        not isinstance(project_file, str)
        or Path(project_file).name != project_file
        or project_file in ("", ".", "..")
    ):
        raise ValueError(f"{cli}: run.project_file must be a plain file name")
    logs = PurePosixPath(str(raw.get("harbor_logs", "")))
    if logs.is_absolute() or ".." in logs.parts:
        raise ValueError(f"{cli}: run.harbor_logs must stay inside the agent's logs")
    return PluginRun(
        skills_dir=str(skills),
        argv=argv,
        effort=tuple(str(part) for part in raw.get("effort") or ()),
        api_key_env=None if key is None else str(key),
        proxy_only=bool(raw.get("proxy_key_env")),
        signin_env=str(raw["signin_env"]) if raw.get("signin_env") else None,
        traces=traces,
        harbor_agent=None if agent is None else str(agent),
        harbor_logs="" if str(logs) == "." else str(logs),
        session_argv=tuple(str(part) for part in raw.get("session_argv", ())),
        checkpoint_traces=checkpoints,
        harbor_source=raw.get("harbor_source"),
        harbor_filename=raw.get("harbor_filename"),
        event_trace=event_trace,
        harbor_stream=raw.get("harbor_stream"),
        gateway_env={
            str(name): str(value)
            for name, value in (raw.get("gateway_env") or {}).items()
        },
        gateway_files=_gateway_files(cli, raw.get("gateway_files")),
        command=tuple(command or ()),
        harbor_siblings=tuple(siblings),
        project_file=project_file,
        external_only=bool(raw.get("external_only")),
        efforts=tuple(str(level) for level in raw.get("efforts") or ()),
    )


def _update_off(raw: object) -> Mapping[str, Mapping[str, str]]:
    """Validate the `[update_off]` table: per Harbor agent, the env names and values
    that stop that CLI replacing its own binary."""
    if not isinstance(raw, dict):
        raise ValueError("update_off must be a table")
    switches: dict[str, Mapping[str, str]] = {}
    for agent, env in raw.items():
        if not isinstance(env, dict) or not all(
            isinstance(value, str)
            and value
            and re.fullmatch(r"[A-Z_][A-Z0-9_]*", str(name))
            for name, value in env.items()
        ):
            raise ValueError(f"update_off.{agent} must map env names to values")
        switches[str(agent)] = MappingProxyType(dict(env))
    return MappingProxyType(switches)


def _row(
    raw: Mapping[str, object],
    update_off: Mapping[str, Mapping[str, str]] = MappingProxyType({}),
) -> PinnedCli:
    """Validate one `[[cli]]` table into a row; the CLI's switch from `update_off`
    joins its env and wins over the row's own value."""
    name, version = str(raw.get("name", "")), str(raw.get("version", ""))
    if not name or not version:
        raise ValueError("every pinned CLI row needs a name and a version")
    named_agent = raw.get("harbor_agent")
    if named_agent is not None and (
        not isinstance(named_agent, str) or not named_agent
    ):
        raise ValueError(f"{name}: harbor_agent must be a name")
    run = _run(name, raw.get("run"))
    if (
        named_agent
        and run is not None
        and run.harbor_agent
        and named_agent != run.harbor_agent
    ):
        raise ValueError(f"{name}: harbor_agent disagrees with run.harbor_agent")
    artifacts = raw.get("artifacts")
    if run is not None and (run.command or run.external_only):
        # The image holds a runner row's interpreter and package, and an external
        # runner installs its own CLI: nothing is fetched.
        if artifacts:
            raise ValueError(f"{name}: a runner row pins no artifacts")
        artifacts = {}
    elif not isinstance(artifacts, dict) or not artifacts:
        raise ValueError(f"{name}: no artifacts")
    signin = raw.get("signin_file")
    if signin is not None:
        path = PurePosixPath(str(signin))
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"{name}: signin_file must stay inside HOME")
    env = raw.get("env") or {}
    if not isinstance(env, dict):
        raise ValueError(f"{name}: env must be a table")
    refusal = raw.get("signin_refusal")
    harbor_agent = (
        str(named_agent)
        if named_agent
        else run.harbor_agent
        if run is not None
        else None
    )
    switch = update_off.get(harbor_agent or name, {})
    return PinnedCli(
        name=name,
        version=version,
        artifacts=MappingProxyType(
            {
                target: _artifact(name, target, spec)
                for target, spec in artifacts.items()
            }
        ),
        env=MappingProxyType({**{str(k): str(v) for k, v in env.items()}, **switch}),
        signin_file=None if signin is None else str(signin),
        signin_refusal=None if refusal is None else str(refusal),
        harbor_agent=harbor_agent,
        run=run,
    )


def load_update_off(path: Path = ROWS_PATH) -> Mapping[str, Mapping[str, str]]:
    """The `[update_off]` table in `path`; a baked rows file carries none."""
    return _update_off(tomllib.loads(path.read_text()).get("update_off", {}))


def load_rows(path: Path = ROWS_PATH) -> tuple[PinnedCli, ...]:
    """Every row in `path`, validated; a repeated name is refused."""
    document = tomllib.loads(path.read_text())
    update_off = _update_off(document.get("update_off", {}))
    rows = tuple(_row(raw, update_off) for raw in document["cli"])
    names = [row.name for row in rows]
    if len(set(names)) != len(names):
        raise ValueError("a pinned CLI name appears twice")
    return rows


PINNED_CLIS: tuple[PinnedCli, ...] = load_rows()
#: Per Harbor agent, the env that stops that CLI replacing its own binary.
UPDATE_OFF: Mapping[str, Mapping[str, str]] = load_update_off()


def pinned_cli(name: str) -> PinnedCli | None:
    """Resolve a native command or its catalog harness to the same pinned row."""
    if found := next((row for row in PINNED_CLIS if row.name == name), None):
        return found
    return next(
        (
            row
            for row in PINNED_CLIS
            # Review (2026-11-17), shown invalid: replace() can change
            # run.harbor_agent and leave the top-level field. The alias test
            # resolves `new-harness` only through this second check.
            if row.harbor_agent == name
            or (row.run is not None and row.run.harbor_agent == name)
        ),
        None,
    )


#: Env the runner adds to every verifier, never an agent: litellm's drop-params switch
#: and a CLI judge's minimum and pinned artifact. None changes what a trial measures.
VERIFIER_RUNNER_ENV = frozenset(
    {
        "LITELLM_DROP_PARAMS",
        "REWARDKIT_JUDGE_MIN_VERSION",
        "REWARDKIT_JUDGE_MIN_ARTIFACTS",
    }
)


def judge_minimum_env(judge: str) -> dict[str, str]:
    """The verifier env holding CLI judge *judge* to its pinned release: the minimum
    and, by `uname -m`, each Linux artifact a grader may install; empty when routed."""
    row = next((row for row in PINNED_CLIS if row.name == judge), None)
    if row is None:
        return {}
    env = {"REWARDKIT_JUDGE_MIN_VERSION": row.version}
    # Companions are not offered: codex 0.159.2 needs its code-mode host only with
    # `features.code_mode_host` on, and 0.4.6 bakes that host beside codex.
    artifacts = {
        _UNAME_MACHINE.get(arch, arch): {
            "url": artifact.url,
            "digest": artifact.digest,
            "member": artifact.member,
        }
        for target, artifact in row.artifacts.items()
        if artifact.member and (arch := target.removeprefix("linux-")) != target
    }
    if artifacts:
        env["REWARDKIT_JUDGE_MIN_ARTIFACTS"] = json.dumps(artifacts, sort_keys=True)
    return env


def plugin_harnesses() -> tuple[str, ...]:
    """Offer catalog harness identities backed by installed plugin instructions."""
    return tuple(
        row.run.harbor_agent or row.name for row in PINNED_CLIS if row.run is not None
    )


def plugin_harnesses_for(
    skill_files: Iterable[str], *, external: bool = False
) -> tuple[str, ...]:
    """The harnesses that can run *skill_files*: vendor CLIs, a runner row whose project
    file they hold, and an `external_only` row for an *external* plugin alone."""
    published = [PurePosixPath(path).parts for path in skill_files]
    return tuple(
        row.run.harbor_agent or row.name
        for row in PINNED_CLIS
        if row.run is not None
        and (external or not row.run.external_only)
        and (
            row.run.project_file is None
            or any(
                len(parts) == 2 and parts[1] == row.run.project_file
                for parts in published
            )
        )
    )


#: `uname -m` inside a Linux container, by the arch an artifact target names.
_UNAME_MACHINE = {"arm64": "aarch64"}


def current_platform() -> str:
    """This host's artifact key: `linux-x86_64`, `darwin-arm64`, and so on."""
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    return f"{sys.platform}-{machine}"


def _hexdigest(path: Path, algo: str) -> str:
    """`path`'s digest under `algo`, read in chunks."""
    digest = hashlib.new(algo)
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _matches(path: Path, digest: str) -> bool:
    """Whether `path` exists and hashes to `digest` (`<algo>:<hex>`)."""
    algo, _, expected = digest.partition(":")
    return path.is_file() and _hexdigest(path, algo) == expected


# test_pinned_clis holds the installer's copy equal; a build ARG would mean a
# Dockerfile, build-script and ARG-test change for one string.

#: The client name every artifact download sends; downloads.cursor.com refuses Python's.
#: `images/verifier/install_judge_clis.py` repeats it, as it cannot import this module.
USER_AGENT = "pinned-cli-fetch/1.0"


def _https_fetch(url: str, dest: Path) -> None:
    """Download `url` to `dest`; only https is ever fetched."""
    if not url.startswith("https://"):
        raise ValueError("pinned CLI artifacts are fetched over https only")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with (
        urllib.request.urlopen(request, timeout=120) as response,
        dest.open("wb") as out,
    ):
        shutil.copyfileobj(response, out, 1024 * 1024)


def _archive(artifact: Artifact, cache: Path, fetch: Fetch) -> Path:
    """The verified download for `artifact` in `cache` (an archive, or the binary
    itself), fetched when absent or bad."""
    cache.mkdir(parents=True, exist_ok=True)
    cached = cache / artifact.digest.replace(":", "-")
    if _matches(cached, artifact.digest):
        return cached
    partial = cached.with_name(cached.name + ".part")
    partial.unlink(missing_ok=True)
    fetch(artifact.url, partial)
    if not _matches(partial, artifact.digest):
        partial.unlink(missing_ok=True)
        raise DigestMismatch(f"{artifact.url} does not match {artifact.digest}")
    partial.replace(cached)
    return cached


def install(
    rows: Sequence[PinnedCli],
    dest: Path,
    *,
    cache: Path,
    target: str | None = None,
    fetch: Fetch = _https_fetch,
) -> list[Path]:
    """Put every row's binary for `target` at `dest/<name>`, each from a verified
    download; an install whose marker and binary still match is left alone."""
    target = target or current_platform()
    dest.mkdir(parents=True, exist_ok=True)
    installed: list[Path] = []
    for row in rows:
        if row.fetches_nothing:
            continue
        artifact = row.artifacts.get(target)
        if artifact is None:
            raise KeyError(f"{row.name} pins no artifact for {target}")
        for name, companion in artifact.companions.items():
            install(
                [
                    PinnedCli(
                        name=name, version=row.version, artifacts={target: companion}
                    )
                ],
                dest,
                cache=cache,
                target=target,
                fetch=fetch,
            )
        binary, marker = dest / row.name, dest / f".{row.name}.digest"
        package = dest / f".{row.name}.pkg"
        recorded = marker.read_text().split() if marker.is_file() else []
        current = recorded[:1] == [artifact.digest] and len(recorded) == 2
        helpers = [dest / PurePosixPath(h).name for h in artifact.helpers]
        if (
            current
            and _matches(binary, f"sha256:{recorded[1]}")
            and all(h.is_file() for h in helpers)
            and (package.is_dir() if artifact.tree else True)
        ):
            installed.append(binary)
            continue
        archive = _archive(artifact, cache, fetch)
        if artifact.tree:
            _extract_tree(
                archive, artifact.tree, package, binary, artifact.member or ""
            )
        elif artifact.member is None:
            _write_binary(archive.open("rb"), binary)
        else:
            with tarfile.open(archive, "r:gz") as tar:
                for helper, path in zip(artifact.helpers, helpers, strict=True):
                    _extract(tar, helper, path)
                _extract(tar, artifact.member, binary)
        marker.write_text(f"{artifact.digest} {_hexdigest(binary, 'sha256')}\n")
        installed.append(binary)
    return installed


def _extract_tree(
    archive: Path, tree: str, package: Path, binary: Path, member: str
) -> None:
    """Extract *tree* from *archive* into *package* and link *binary* at *member*."""
    prefix = tree.strip("/") + "/"
    if package.exists():
        shutil.rmtree(package)
    package.mkdir(mode=0o755)
    with tarfile.open(archive, "r:gz") as tar:
        for item in tar.getmembers():
            if not item.name.startswith(prefix) or item.isdir():
                continue
            relative = PurePosixPath(item.name[len(prefix) :])
            if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                raise DigestMismatch(f"{item.name} escapes {tree}")
            path = package / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if item.issym():
                # A link stays inside the package, so a later member cannot be
                # written through it. This archive's own links are relative.
                link = PurePosixPath(item.linkname)
                joined = PurePosixPath(*relative.parts[:-1]) / link
                if (
                    not item.linkname
                    or link.is_absolute()
                    or ".." in link.parts
                    or ".." in joined.parts
                ):
                    raise DigestMismatch(f"{item.name} links outside {tree}")
                path.symlink_to(item.linkname)
                continue
            if not item.isfile():
                raise DigestMismatch(f"{item.name} is not a file or symlink in {tree}")
            _extract(tar, item.name, path)
    target = package / member
    if not target.is_file():
        raise DigestMismatch(f"{member} is not a file in {tree}")
    if binary.exists() or binary.is_symlink():
        binary.unlink()
    binary.symlink_to(Path(os.path.relpath(target, binary.parent)))


def _extract(tar: tarfile.TarFile, name: str, path: Path) -> None:
    """Write the regular file *name* of *tar* to *path* at 0755, via a partial file."""
    member = tar.getmember(name)
    source = tar.extractfile(member) if member.isfile() else None
    if source is None:
        raise DigestMismatch(f"{name} is not a file in the archive")
    _write_binary(source, path)


def _write_binary(source: IO[bytes], path: Path) -> None:
    """Copy *source* to *path* at 0755 through a partial file, closing *source*."""
    partial = path.with_name(f".{path.name}.part")
    with source, partial.open("wb") as out:
        shutil.copyfileobj(source, out, 1024 * 1024)
    partial.chmod(0o755)
    partial.replace(path)


def _mkdir_private(path: Path) -> None:
    """Create `path` and any missing parents at 0700 (mkdir's mode meets the umask)."""
    missing = [p for p in (path, *path.parents) if not p.exists()]
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)


def make_home(root: Path, cli: RunsInHome, secret: str | None = None) -> Path:
    """A fresh 0700 home under the declared `root`, holding only `cli`'s sign-in
    file when `secret` is given; the caller removes it."""
    root = root.resolve()  # HOME and TMPDIR must not depend on the child's cwd
    _mkdir_private(root)
    home = Path(tempfile.mkdtemp(prefix=HOME_PREFIX, dir=root))
    try:
        (home / "tmp").mkdir(mode=0o700)
        if secret is not None:
            if cli.signin_file is None:
                raise ValueError(f"{cli.name} takes no sign-in file")
            path = home / cli.signin_file
            _mkdir_private(path.parent)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as out:
                out.write(secret)
    except BaseException:
        shutil.rmtree(home, ignore_errors=True)
        raise
    return home


def plain_file(root: Path, path: Path) -> bool:
    """Whether *path* is a regular file under *root* reached through no link, so a
    trusted reader never follows a link a CLI or its agent left in its home."""
    try:
        info = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and resolved == path
        and resolved.is_relative_to(root)
    )


#: Captured once at import time so tests wrapping `os.open` still see dir_fd support.
_SUPPORTS_DIR_FD = os.open in os.supports_dir_fd
#: Errnos meaning absent, symlink, or non-regular (operational errors propagate).
_NON_PLAIN_ERRNOS = frozenset(
    code
    for name in (
        "ENOENT",
        "ELOOP",
        "ENOTDIR",
        "EISDIR",
        "ENXIO",
        "EMLINK",
        "EOPNOTSUPP",
    )
    if (code := getattr(errno, name, None)) is not None
)


def open_plain_file(root: Path, path: Path) -> IO[bytes] | None:
    """Open regular *path* under *root* via unfollowed `dir_fd`s and one
    `O_NOFOLLOW | O_NONBLOCK` descriptor; None when absent, a link, or non-regular."""
    if path.is_absolute() != root.is_absolute():
        return None
    try:
        rel = path.relative_to(root)
    except ValueError:
        return None
    parts = rel.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or not _SUPPORTS_DIR_FD
    ):
        return None
    cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec
    parent_fd = -1
    leaf_fd = -1
    try:
        parent_fd = os.open(root, dir_flags)
        for part in parts[:-1]:
            next_fd = os.open(part, dir_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        leaf_fd = os.open(parts[-1], file_flags, dir_fd=parent_fd)
        if not stat.S_ISREG(os.fstat(leaf_fd).st_mode):
            return None
        stream = os.fdopen(leaf_fd, "rb")
        leaf_fd = -1
        return stream
    except OSError as exc:
        if exc.errno in _NON_PLAIN_ERRNOS:
            return None
        raise
    finally:
        if leaf_fd >= 0:
            os.close(leaf_fd)
        if parent_fd >= 0:
            os.close(parent_fd)


def read_plain_bytes(
    root: Path, path: Path, *, max_bytes: int | None = None
) -> bytes | None:
    """Read regular *path* under *root* through one `open_plain_file` descriptor;
    None when absent, a link, non-regular, unreadable, or larger than *max_bytes*."""
    try:
        stream = open_plain_file(root, path)
        if stream is None:
            return None
        with stream:
            if max_bytes is not None:
                if os.fstat(stream.fileno()).st_size > max_bytes:
                    return None
                data = stream.read(max_bytes + 1)
                return None if len(data) > max_bytes else data
            return stream.read()
    except OSError:
        return None


def child_env(cli: RunsInHome, home: Path) -> dict[str, str]:
    """The whole environment `cli` runs with: the allowlisted parent variables,
    `HOME` and `TMPDIR` inside its own home, then the row's own settings."""
    env = {name: os.environ[name] for name in INHERITED_ENV if name in os.environ}
    env.update(HOME=str(home), TMPDIR=str(home / "tmp"))
    env.update(cli.env)
    return env


def sweep_homes(root: Path, *, older_than: float = STALE_HOME_SECONDS) -> None:
    """Remove `ge-cli-*` homes a dead process left under `root`; live calls stay."""
    if not root.is_dir():
        return
    cutoff = time.time() - older_than
    for child in root.iterdir():
        if (
            child.name.startswith(HOME_PREFIX)
            and child.is_dir()
            and not child.is_symlink()
            and child.stat().st_mtime < cutoff
        ):
            shutil.rmtree(child, ignore_errors=True)


def plugin_binary(name: str, *, conversational: bool = False) -> Path | None:
    """Use pinned conversation binaries; one-shot runs prefer the base image."""
    if row := pinned_cli(name):
        name = row.name
        if row.run is not None and row.is_runner:
            # A runner row has no binary of its own: it runs the image's interpreter.
            runner = shutil.which(row.run.command[0])
            return Path(runner) if runner else None
    if not conversational and (installed := shutil.which(name)):
        return Path(installed)
    pinned = CONVERSATION_CLI_DIR / name
    return pinned if pinned.is_file() else None


def check(rows: Sequence[PinnedCli], bindir: Path, *, home_base: Path) -> None:
    """Run each `<bindir>/<name> --version` in its own home under `home_base` and
    refuse any binary that does not report its row's version."""
    bindir = bindir.resolve()  # the binary runs with its fresh home as the cwd
    for row in rows:
        if row.fetches_nothing:
            continue  # no binary to ask
        home = make_home(home_base, row)
        try:
            done = subprocess.run(
                [str(bindir / row.name), "--version"],
                env=child_env(row, home),
                cwd=home,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        finally:
            shutil.rmtree(home, ignore_errors=True)
        if done.returncode != 0 or row.version not in done.stdout.split():
            raise VersionMismatch(
                f"{row.name} --version did not report {row.version}: "
                f"{done.stdout.strip()[:200]!r}"
            )


def verify(
    rows: Sequence[PinnedCli], *, cache: Path, fetch: Fetch = _https_fetch
) -> None:
    """Fetch every platform's artifact for every row and check each digest."""
    for row in rows:
        pending = list(row.artifacts.values())
        while pending:
            artifact = pending.pop()
            _archive(artifact, cache, fetch)
            pending.extend(artifact.companions.values())


def main(argv: list[str] | None = None) -> int:
    """`install`, `check` or `verify` the pinned CLIs from the command line."""
    parser = argparse.ArgumentParser(prog="pinned_clis", description=__doc__)
    parser.add_argument("--rows", type=Path, default=ROWS_PATH)
    parser.add_argument("--plugins", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    install_cmd = commands.add_parser("install")
    install_cmd.add_argument("--dest", type=Path, required=True)
    install_cmd.add_argument("--cache", type=Path, required=True)
    check_cmd = commands.add_parser("check")
    check_cmd.add_argument("--bindir", type=Path, required=True)
    check_cmd.add_argument("--home-base", type=Path, required=True)
    verify_cmd = commands.add_parser("verify")
    verify_cmd.add_argument("--cache", type=Path, required=True)
    args = parser.parse_args(argv)
    rows = load_rows(args.rows)
    if args.plugins:
        rows = tuple(row for row in rows if row.run is not None)
    if args.command == "install":
        for binary in install(rows, args.dest, cache=args.cache):
            print(f"installed {binary}")
    elif args.command == "check":
        check(rows, args.bindir, home_base=args.home_base)
        print(", ".join(f"{row.name} {row.version}" for row in rows), "ok")
    else:
        verify(rows, cache=args.cache)
        print("every pinned artifact matches its digest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
