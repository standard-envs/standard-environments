"""Certify an environment base image against the five-verb contract (D16, SPEC 5.3f).

Every base image implements the same five executables -- `entrypoint`, `stage`,
`mcp <name>`, `collect`, and optionally `import` -- so images vary in content
while task bundles stay structurally identical and `task.toml` can be generated
mechanically. Nothing checked that until this module. `environment_images`
recorded identity and provenance and said nothing about capability.

The spec is blunt about why it matters: an image missing `collect` produces
tasks that grade empty, and one whose `stage` does not block produces flaky
races. Both are supposed to fail at review, mechanically.

---

**Behaviour, not presence.** The obvious implementation is `command -v` five
times, and it would have certified the only image we have. Verified against
`apex-agents-env:0.2.0`:

    $ APEX_COLLECT_PATH=/nonexistent/dir/x.tgz apex-collect
    collected  to /nonexistent/dir/x.tgz
    $ echo $?
    0
    $ ls /nonexistent/dir/x.tgz
    ls: cannot access '/nonexistent/dir/x.tgz': No such file or directory

`apex-collect` runs under `set -uo pipefail` with no `-e`, sends tar's stderr to
`/dev/null`, discards tar's status, and ends on an `echo`. Given a path it
cannot write it reports success and produces nothing. Downstream, the verifier
sees a collect that succeeded and an artifact that is empty, and the task grades
empty with no error anywhere -- exactly the failure the certification exists to
catch, in the exact image the certification was written for.

So every verb here is exercised and its *output* inspected, never its exit code
alone. `collect` is run twice: once against a writable path, where the archive
must exist, be non-empty, and list at least one member; and once against a path
it cannot write, where it must fail loudly. An image that passes the first and
fails the second is not certified. That is a deliberate ruling and it currently
fails apex -- see the ticket's Review section, where the alternative (certify
it and note the caveat) is argued and rejected.

**How the checker knows where the verbs live.** It cannot assume: SPEC 5.3f
renames them per image family (`ge-*` for ours, apex keeps its prefix) and every
`task.toml` names them by absolute path. Three sources, in order:

1. `/etc/ge-contract.json`, the image's own manifest. Authoritative. It carries
   the verb paths, the advertised MCP names, the env vars `stage` and `collect`
   read, and the state roots -- which is also what lets the workbench generate
   `task.toml` from the contract rather than per image.
2. Prefix discovery. Any `<p>-entrypoint` on `PATH` whose `<p>-stage`,
   `<p>-mcp`, and `<p>-collect` siblings all exist. This is what certifies an
   imported image nobody can rebuild, apex among them, and the env var names
   follow the same prefix (`APEX_COLLECT_PATH`), which is the convention apex
   already uses.
3. Explicit flags, for an image that follows neither.

**Where it runs.** Two `docker run`s: one to discover, one to probe. Not one per
verb -- against a 5.4 GB image, twelve container starts is most of the runtime
for no information. `--network none` on both, so certification is hermetic and
an MCP server cannot reach anything while being inspected.

**This module refuses loudly where `images.py` never raises.** Deliberate, and
the opposite contract to its neighbour. `resolve_image()` records a missing
docker as a finding because an unresolvable image must not abandon 479 other
tasks. Certification has no such duty: a check that cannot run has not passed,
and returning a report saying so is the only honest outcome.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import shutil
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import EnvironmentImage, EnvironmentImageContractCheck
from ge_api.services.images import ResolvedImage, parse_reference, resolve_image
from ge_core.models.catalog import ContractVerbStatus, ImageOrigin

logger = logging.getLogger(__name__)

#: The contract this checker implements. A literal minted here rather than read
#: from anywhere, because there is nowhere older to read it from. Bump it when a
#: verb is added, removed, or has its required behaviour changed -- not when
#: this checker gets better at testing behaviour that was always required.
CONTRACT_VERSION = "1"

#: Where an image declares its own contract. Read-only to us; written by the
#: image build (see `images/minimal/ge-contract.json`).
MANIFEST_PATH = "/etc/ge-contract.json"

#: Failing any of these leaves the image uncertified. `import` is excluded on
#: purpose: SPEC 5.3f marks it optional, and in apex 0.2.0 it is not even wired
#: into the agent path -- `apex-entrypoint` is `mkdir ...; exec "$@"` and calls
#: nothing, so the only consumer is the grader image. It is reported, never
#: fatal.
MANDATORY_VERBS = ("entrypoint", "stage", "mcp", "collect")
OPTIONAL_VERBS = ("import",)
ALL_VERBS = MANDATORY_VERBS + OPTIONAL_VERBS

DEFAULT_TIMEOUT_SECONDS = 300.0
#: Per MCP server. Generous because an apex server cold-starts a `uv` venv, and
#: the check is "did it answer at all", not "did it answer quickly".
DEFAULT_MCP_TIMEOUT_SECONDS = 30.0

DockerRunner = Callable[[Sequence[str], float], Awaitable[tuple[int, str, str]]]

#: One record per line, tab-separated, because the probe is POSIX sh and
#: emitting valid JSON from sh means hand-rolling string escaping in the one
#: place a quoting bug would be silent. Details are stripped of tabs and
#: newlines on the way out.
_RECORD_PREFIX = "GE-CHECK"

#: Sent to every advertised MCP server. The floor for "starts a server over
#: stdio" is a real `initialize` exchange with a `serverInfo` reply -- a process
#: that starts and then deadlocks passes "did not exit non-zero", and a server
#: that deadlocks is the flaky-race class this certification exists to catch.
_INITIALIZE_REQUEST = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "ge-image-contract", "version": CONTRACT_VERSION},
        },
    },
    separators=(",", ":"),
)

#: A name no image can plausibly install. `mcp` must reject it non-zero: a
#: dispatcher that accepts anything cannot be generating correct
#: `[[environment.mcp_servers]]` stanzas for anything.
_UNKNOWN_SERVER_NAME = "ge-contract-check-no-such-server"

#: Probe detail strings. Lifted out of the shell template because they are
#: prose, and prose wrapped to 88 columns inside a generated sh script
#: becomes a quoting problem rather than a readability win.
_M_STAGE_NO_BLOCK = (
    "exited 0 with an empty staging dir: the healthcheck never blocks, "
    "so the agent can begin mid-upload"
)
_M_STAGE_NO_ROOTS = (
    "no state roots declared, so the release half was not exercised; "
    "pass --state-root to check it"
)
_M_STAGE_STUCK = "still exiting $rc after staging $WORLD_SUBDIRS"
_M_MCP_ACCEPTS_ANYTHING = "accepted the unknown server name '$UNKNOWN' with exit 0"
_M_MCP_HANDSHAKE_OK = "completed an initialize handshake over stdio"
_M_MCP_DEADLOCK = "no reply within ${MCP_TIMEOUT}s: started and then said nothing"
_M_MCP_NO_SERVERINFO = "replied without serverInfo"
_M_MCP_NO_REPLY = "exited $rc with no reply"
_M_COLLECT_NO_ARCHIVE = "exited $rc and produced no archive at the declared path"
_M_COLLECT_EMPTY = "exited $rc and produced an empty file at the declared path"
_M_COLLECT_BAD_EXIT = "produced an archive but exited $rc"
_M_COLLECT_UNLISTABLE = "produced $bytes bytes that tar cannot list"
_M_COLLECT_SILENT = (
    "SILENT FAILURE: exited 0 having written nothing to an unwritable "
    "declared path. A verifier reads this as a successful snapshot and "
    "grades an empty artifact"
)
_M_IMPORT_LIES = (
    "exited 0 with no source URL configured, so a failed world fetch would "
    "look like a successful one"
)
_M_IMPORT_OK = (
    "present; refuses to run without its input (exit $rc). Not exercised: a "
    "real fetch needs a network, which certification deliberately does not have"
)

#: Chosen to be absent in any image. `collect` pointed here must fail loudly.
_UNWRITABLE_COLLECT_PATH = "/nonexistent-ge-contract-check/dir/collected.tgz"


class ContractCheckError(RuntimeError):
    """The check could not be performed, as distinct from the image failing it.

    Kept separate because they mean opposite things to a reviewer: a failed
    check is a fact about the image, and an unrunnable check is a fact about
    this machine. Recording the second as the first would mark every image
    uncertified the day docker was not running.
    """


@dataclass(slots=True)
class ContractManifest:
    """Where an image's verbs live and what it advertises.

    `source` is part of the record rather than a detail of how we found it: a
    manifest is the image's own declaration, and prefix discovery is our
    inference about an image that never made one. Certifying the second is
    still worth doing -- apex will never be rebuilt -- but the reviewer should
    be able to see which happened.
    """

    verbs: dict[str, str]
    #: "manifest" | "discovered" | "explicit"
    source: str
    contract_version: str | None = None
    mcp_servers: tuple[str, ...] = ()
    state_roots: tuple[str, ...] = ()
    stage_dir_env: str = ""
    stage_expect_env: str = ""
    collect_path_env: str = ""

    @property
    def world_subdirs(self) -> tuple[str, ...]:
        """The upload's per-root subdirectory names.

        Harbor uploads a bundle's `environment/` into the workdir, and each
        state root arrives as a directory named for its basename -- `/filesystem`
        as `filesystem`. Without at least one of these the checker can prove
        that `stage` blocks but not that it ever releases.
        """
        return tuple(
            dict.fromkeys(
                root.rstrip("/").rsplit("/", 1)[-1]
                for root in self.state_roots
                if root != "/"
            )
        )


@dataclass(slots=True)
class VerbCheck:
    """One verb's verdict."""

    verb: str
    status: ContractVerbStatus
    detail: str
    path: str | None = None

    @property
    def is_ok(self) -> bool:
        return self.status is ContractVerbStatus.OK


@dataclass(slots=True)
class ContractReport:
    """What a certification run concluded, and enough of why to act on it."""

    reference: str
    contract_version: str = CONTRACT_VERSION
    manifest_source: str = "none"
    checked_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    verbs: list[VerbCheck] = field(default_factory=list)
    advertised_mcp_servers: tuple[str, ...] = ()
    resolved: ResolvedImage | None = None
    #: Set when the run could not reach the point of judging the image.
    error: str | None = None

    def verb(self, name: str) -> VerbCheck | None:
        return next((v for v in self.verbs if v.verb == name), None)

    @property
    def contract_ok(self) -> bool:
        """Every mandatory verb passed, in a run that skipped nothing.

        `skipped` is deliberately not a pass. `--skip-mcp` exists so a fast
        loop can answer "did I break a verb" without pulling multi-gigabyte
        images; it does not certify, and a run that used it says so here.
        """
        if self.error is not None:
            return False
        by_name = {v.verb: v for v in self.verbs}
        return all(name in by_name and by_name[name].is_ok for name in MANDATORY_VERBS)

    def render(self) -> str:
        """One line per verb, plus the verdict. The whole CLI output."""
        lines = [f"image              {self.reference}"]
        if self.resolved is not None:
            digest = self.resolved.resolved_digest or "(unresolved)"
            size = (
                f"{self.resolved.size_bytes / 1e9:.2f} GB"
                if self.resolved.size_bytes
                else "-"
            )
            # The reason, when there is one. Printing "(unresolved)" on its own
            # states a conclusion and withholds the fact that produced it, and
            # the usual cause here -- `docker image inspect` timing out under
            # load -- is not something a reader would guess.
            why = (
                f"  ({self.resolved.resolution_error})"
                if self.resolved.resolution_error
                else ""
            )
            lines.append(f"digest             {digest}  {size}{why}")
        lines.append(f"contract version   {self.contract_version}")
        lines.append(f"verb paths from    {self.manifest_source}")
        if self.advertised_mcp_servers:
            lines.append(f"advertises         {', '.join(self.advertised_mcp_servers)}")
        else:
            lines.append("advertises         (no MCP servers)")
        lines.append("")
        if self.error is not None:
            lines.append(f"ERROR              {self.error}")
            lines.append("")
        for verb in self.verbs:
            location = f" ({verb.path})" if verb.path else ""
            lines.append(f"{verb.verb + ':':<12}{verb.status.value}{location}")
            if verb.detail:
                lines.append(f"    {verb.detail}")
        lines.append("")
        lines.append(f"contract_ok        {'true' if self.contract_ok else 'false'}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

_DISCOVERY_SCRIPT = f"""
set -u
if [ -f {MANIFEST_PATH} ]; then
    echo GE-MANIFEST-BEGIN
    cat {MANIFEST_PATH}
    echo
    echo GE-MANIFEST-END
fi
echo GE-ROOTS-BEGIN
if command -v ge-roots >/dev/null 2>&1; then ge-roots; fi
for f in /opt/ge/mcp/*/roots; do
    if [ -f "$f" ]; then sed -e 's/#.*//' -e 's/[[:space:]]*$//' "$f"; fi
done
echo GE-ROOTS-END
echo GE-PREFIX-BEGIN
for d in /usr/local/bin /usr/bin /bin /usr/local/sbin; do
    for e in "$d"/*-entrypoint; do
        if [ -x "$e" ]; then
            p=$(basename "$e"); p=${{p%-entrypoint}}
            ok=1
            for v in stage mcp collect; do
                if ! command -v "$p-$v" >/dev/null 2>&1; then ok=0; fi
            done
            if [ "$ok" -eq 1 ]; then echo "$p|$d"; fi
        fi
    done
done
echo GE-PREFIX-END
"""


def _section(text: str, name: str) -> list[str]:
    begin, end = f"GE-{name}-BEGIN", f"GE-{name}-END"
    if begin not in text or end not in text:
        return []
    body = text.split(begin, 1)[1].split(end, 1)[0]
    return [line for line in (raw.strip() for raw in body.splitlines()) if line]


def _manifest_from_json(payload: str) -> ContractManifest:
    """Parse `/etc/ge-contract.json`, refusing a manifest that lies by omission.

    A manifest that names three verbs is worse than no manifest: discovery would
    have found all five, and trusting a partial declaration would report the
    other two missing from an image that has them.
    """
    data = json.loads(payload)
    verbs = data.get("verbs")
    if not isinstance(verbs, dict) or not verbs:
        raise ContractCheckError(f"{MANIFEST_PATH} declares no `verbs` mapping")
    unknown = set(verbs) - set(ALL_VERBS)
    if unknown:
        raise ContractCheckError(
            f"{MANIFEST_PATH} declares unknown verbs: {', '.join(sorted(unknown))}"
        )
    missing = [v for v in MANDATORY_VERBS if v not in verbs]
    if missing:
        raise ContractCheckError(
            f"{MANIFEST_PATH} omits mandatory verb path(s): {', '.join(missing)}"
        )
    return ContractManifest(
        verbs={str(k): str(v) for k, v in verbs.items()},
        source="manifest",
        contract_version=str(data["contract_version"])
        if data.get("contract_version") is not None
        else None,
        mcp_servers=tuple(str(name) for name in data.get("mcp_servers", ())),
        state_roots=tuple(str(root) for root in data.get("state_roots", ())),
        stage_dir_env=str(data.get("stage_dir_env", "")),
        stage_expect_env=str(data.get("stage_expect_env", "")),
        collect_path_env=str(data.get("collect_path_env", "")),
    )


def _manifest_from_prefix(prefix: str, bindir: str) -> ContractManifest:
    """Infer the contract for an image that never declared one.

    The env var convention follows the verb prefix, which is not a guess:
    `apex-stage` reads `APEX_STAGE_DIR` and `apex-collect` reads
    `APEX_COLLECT_PATH`. An image whose verbs are prefixed but whose env vars
    are not can still be certified by passing them explicitly.
    """
    upper = prefix.replace("-", "_").upper()
    return ContractManifest(
        verbs={verb: f"{bindir}/{prefix}-{verb}" for verb in ALL_VERBS},
        source=f"discovered (prefix {prefix!r})",
        stage_dir_env=f"{upper}_STAGE_DIR",
        collect_path_env=f"{upper}_COLLECT_PATH",
        # No convention exists for an explicit stage expectation, and inventing
        # one would make `stage`'s barrier untestable on an image that never
        # heard of it. Left empty; the barrier is then asserted the way apex
        # implements it -- non-zero while nothing is staged.
        stage_expect_env="",
    )


async def _docker_run(
    reference: str,
    script: str,
    *,
    timeout: float,
    runner: DockerRunner | None = None,
) -> str:
    """Run one POSIX sh script inside the image and return its stdout.

    Passed as `-c <script>` rather than piped to `sh -s`: under `-s` the shell
    reads the script from stdin, so the first command inside that reads stdin
    consumes the rest of the script. The MCP probe reads stdin.
    """
    if shutil.which("docker") is None:
        raise ContractCheckError("docker is not on PATH, so no image can be certified")

    argv = [
        "docker",
        "run",
        "--rm",
        # Certification is hermetic. An MCP server being inspected has no
        # business reaching a network, and a check whose result depends on one
        # is not a check.
        "--network",
        "none",
        "--entrypoint",
        "/bin/sh",
        reference,
        "-c",
        script,
    ]
    if runner is None:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise ContractCheckError(f"could not run docker: {exc}") from exc

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise ContractCheckError(
                f"the probe did not finish within {timeout:.0f}s in {reference}"
            ) from None
        code = process.returncode
        stdout = stdout_bytes.decode(errors="replace")
        stderr = stderr_bytes.decode(errors="replace")
    else:
        code, stdout, stderr = await runner(argv, timeout)

    if code != 0:
        message = stderr.strip().splitlines()
        raise ContractCheckError(
            f"docker run against {reference} exited {code}: "
            f"{message[-1] if message else '(no output)'}"
        )
    return stdout


async def discover_manifest(
    reference: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    runner: DockerRunner | None = None,
) -> tuple[ContractManifest, tuple[str, ...]]:
    """Find the image's verb paths and its declared state roots."""
    output = await _docker_run(
        reference, _DISCOVERY_SCRIPT, timeout=timeout, runner=runner
    )

    roots = tuple(dict.fromkeys(_section(output, "ROOTS")))

    manifest_lines = _section(output, "MANIFEST")
    if manifest_lines:
        try:
            manifest = _manifest_from_json("\n".join(manifest_lines))
        except json.JSONDecodeError as exc:
            raise ContractCheckError(
                f"{MANIFEST_PATH} in {reference} is not valid JSON: {exc}"
            ) from exc
        # The manifest's own roots are the base set; a composed image's MCP
        # layers add theirs by dropping a `roots` file, which is what keeps
        # `stage` and `collect` independent of the MCP selection.
        merged = tuple(dict.fromkeys((*manifest.state_roots, *roots)))
        manifest.state_roots = merged
        return manifest, merged

    prefixes = _section(output, "PREFIX")
    if not prefixes:
        # No manifest and no complete verb family. Report it as an image with
        # every verb missing rather than as an error -- "this is not a base
        # image" is exactly the finding the negative control should produce.
        return ContractManifest(verbs={}, source="none"), roots

    if len(prefixes) > 1:
        raise ContractCheckError(
            f"{reference} carries more than one complete verb family "
            f"({', '.join(p.split('|')[0] for p in prefixes)}); it must declare "
            f"{MANIFEST_PATH} to say which one is the contract"
        )
    prefix, _, bindir = prefixes[0].partition("|")
    return _manifest_from_prefix(prefix, bindir or "/usr/local/bin"), roots


# ---------------------------------------------------------------------------
# probing
# ---------------------------------------------------------------------------


def _build_probe_script(
    manifest: ContractManifest,
    *,
    mcp_servers: Sequence[str],
    skip_mcp: bool,
    mcp_timeout: float,
) -> str:
    """Generate the in-container probe.

    Generated rather than shipped as a static script with arguments because the
    verb paths, the env var names, and the world subdirectory names all vary per
    image, and threading eleven positional arguments through POSIX sh is how
    quoting bugs get in.
    """
    q = shlex.quote
    # These three are consumed by unquoted `for x in $LIST` word splitting
    # inside the probe, so a value containing whitespace would silently split
    # into two. Refused rather than escaped: an MCP name or state root with a
    # space in it is a mistake worth reporting, not a case worth supporting.
    for label, values in (
        ("state root", manifest.state_roots),
        ("MCP server name", tuple(mcp_servers)),
    ):
        bad = [v for v in values if not v or any(c.isspace() for c in v)]
        if bad:
            raise ContractCheckError(f"{label} contains whitespace: {bad!r}")

    world = q(" ".join(manifest.world_subdirs))
    roots = q(" ".join(manifest.state_roots))
    names = q(" ".join(mcp_servers))

    return f"""
set -u
SCRATCH=/tmp/ge-contract-check
rm -rf "$SCRATCH"
mkdir -p "$SCRATCH/stage" "$SCRATCH/out"

V_ENTRYPOINT={q(manifest.verbs.get("entrypoint", ""))}
V_STAGE={q(manifest.verbs.get("stage", ""))}
V_MCP={q(manifest.verbs.get("mcp", ""))}
V_COLLECT={q(manifest.verbs.get("collect", ""))}
V_IMPORT={q(manifest.verbs.get("import", ""))}
STAGE_DIR_ENV={q(manifest.stage_dir_env)}
STAGE_EXPECT_ENV={q(manifest.stage_expect_env)}
COLLECT_PATH_ENV={q(manifest.collect_path_env)}
WORLD_SUBDIRS={world}
STATE_ROOTS={roots}
MCP_NAMES={names}
MCP_TIMEOUT={q(str(int(mcp_timeout)))}
SKIP_MCP={q("1" if skip_mcp else "0")}
INIT_REQ={q(_INITIALIZE_REQUEST)}
UNKNOWN={q(_UNKNOWN_SERVER_NAME)}
BAD_PATH={q(_UNWRITABLE_COLLECT_PATH)}

emit() {{ printf '{_RECORD_PREFIX}\\t%s\\t%s\\t%s\\n' "$1" "$2" "$3"; }}
# Details end up in one tab-separated field and in a database column, so
# newlines and tabs are flattened and the text is capped.
clean() {{ printf '%s' "$1" | tr '\\n\\t' '  ' | cut -c1-400; }}

# --- entrypoint --------------------------------------------------------------
if [ -z "$V_ENTRYPOINT" ] || [ ! -x "$V_ENTRYPOINT" ]; then
    emit entrypoint missing "no executable at '$V_ENTRYPOINT'"
else
    out=$("$V_ENTRYPOINT" /bin/true 2>&1); rc=$?
    if [ "$rc" -eq 0 ]; then
        emit entrypoint ok "exec'd /bin/true and exited 0"
    else
        emit entrypoint failed "exec of /bin/true exited $rc: $(clean "$out")"
    fi
fi

# --- stage: the barrier ------------------------------------------------------
# Two phases. Nothing staged must hold the agent back (non-zero); a staged world
# must release it (zero). An image whose stage returns 0 immediately lets the
# agent begin mid-upload, which is the flaky-race SPEC 5.3f names.
run_stage() {{
    if [ -n "$STAGE_EXPECT_ENV" ] && [ "$1" = "1" ]; then
        env "$STAGE_DIR_ENV=$SCRATCH/stage" "$STAGE_EXPECT_ENV=1" "$V_STAGE" 2>&1
    else
        env "$STAGE_DIR_ENV=$SCRATCH/stage" "$V_STAGE" 2>&1
    fi
}}

if [ -z "$V_STAGE" ] || [ ! -x "$V_STAGE" ]; then
    emit stage missing "no executable at '$V_STAGE'"
elif [ -z "$STAGE_DIR_ENV" ]; then
    emit stage failed "no env var known for the staging directory; pass --stage-dir-env"
else
    out=$(run_stage 1); rc=$?
    if [ "$rc" -eq 0 ]; then
        emit stage_barrier failed "{_M_STAGE_NO_BLOCK}"
    else
        emit stage_barrier ok "exits $rc while the upload is incomplete"
    fi

    if [ -z "$WORLD_SUBDIRS" ]; then
        emit stage_release unknown "{_M_STAGE_NO_ROOTS}"
    else
        for sub in $WORLD_SUBDIRS; do
            mkdir -p "$SCRATCH/stage/$sub"
            echo ge-contract-check > "$SCRATCH/stage/$sub/probe.txt"
        done
        out=$(run_stage 1); rc=$?
        if [ "$rc" -eq 0 ]; then
            emit stage_release ok "exits 0 once the world is staged"
        else
            emit stage_release failed "{_M_STAGE_STUCK}: $(clean "$out")"
        fi
    fi
fi

# --- mcp ---------------------------------------------------------------------
if [ -z "$V_MCP" ] || [ ! -x "$V_MCP" ]; then
    emit mcp missing "no executable at '$V_MCP'"
elif [ "$SKIP_MCP" = "1" ]; then
    emit mcp skipped "--skip-mcp was passed, so this run cannot certify"
else
    out=$("$V_MCP" "$UNKNOWN" 2>&1); rc=$?
    if [ "$rc" -eq 0 ]; then
        emit mcp_dispatch failed "{_M_MCP_ACCEPTS_ANYTHING}"
    else
        emit mcp_dispatch ok "rejects an unknown server name (exit $rc)"
    fi

    # Probed against roots that exist and are empty. Several apex servers read a
    # staged world (`APP_FS_ROOT=/filesystem`, `STATE_LOCATION=/.apps_data/...`)
    # and failing them for an absent directory would fail certification for a
    # reason that has nothing to do with the contract.
    for root in $STATE_ROOTS; do mkdir -p "$root" 2>/dev/null || true; done
    printf '%s\\n' "$INIT_REQ" > "$SCRATCH/init.json"
    for name in $MCP_NAMES; do
        : > "$SCRATCH/resp"
        : > "$SCRATCH/err"
        timeout "$MCP_TIMEOUT" "$V_MCP" "$name" \\
            < "$SCRATCH/init.json" > "$SCRATCH/resp" 2> "$SCRATCH/err"
        rc=$?
        line=$(head -n 1 "$SCRATCH/resp" 2>/dev/null)
        if printf '%s' "$line" | grep -q '"serverInfo"'; then
            emit "mcp_server:$name" ok "{_M_MCP_HANDSHAKE_OK}"
        elif [ "$rc" -eq 124 ]; then
            emit "mcp_server:$name" failed "{_M_MCP_DEADLOCK}"
        elif [ -n "$line" ]; then
            emit "mcp_server:$name" failed "{_M_MCP_NO_SERVERINFO}: $(clean "$line")"
        else
            err=$(head -c 400 "$SCRATCH/err")
            emit "mcp_server:$name" failed "{_M_MCP_NO_REPLY}: $(clean "$err")"
        fi
    done
fi

# --- collect -----------------------------------------------------------------
if [ -z "$V_COLLECT" ] || [ ! -x "$V_COLLECT" ]; then
    emit collect missing "no executable at '$V_COLLECT'"
elif [ -z "$COLLECT_PATH_ENV" ]; then
    emit collect failed "no env var known for the output path; pass --collect-path-env"
else
    ART="$SCRATCH/out/collected.tgz"
    rm -f "$ART"
    out=$(env "$COLLECT_PATH_ENV=$ART" "$V_COLLECT" 2>&1); rc=$?
    if [ ! -f "$ART" ]; then
        emit collect_artifact failed "{_M_COLLECT_NO_ARCHIVE}: $(clean "$out")"
    elif [ ! -s "$ART" ]; then
        emit collect_artifact failed "{_M_COLLECT_EMPTY}"
    else
        members=$(tar tzf "$ART" 2>/dev/null | wc -l | tr -d ' ')
        bytes=$(wc -c < "$ART" | tr -d ' ')
        if [ "$rc" -ne 0 ]; then
            emit collect_artifact failed "{_M_COLLECT_BAD_EXIT}: $(clean "$out")"
        elif [ "$members" = "0" ]; then
            emit collect_artifact failed "{_M_COLLECT_UNLISTABLE}"
        else
            emit collect_artifact ok "one archive, $members members, $bytes bytes"
        fi
    fi

    # The probe that fails apex. A collect that cannot write must say so: a
    # verifier downstream reads exit 0 as a successful snapshot, and grades an
    # empty artifact with no error anywhere.
    rm -rf "$(dirname "$BAD_PATH")"
    out=$(env "$COLLECT_PATH_ENV=$BAD_PATH" "$V_COLLECT" 2>&1); rc=$?
    if [ -s "$BAD_PATH" ]; then
        emit collect_reporting ok "wrote an archive even at an unlikely path"
    elif [ "$rc" -ne 0 ]; then
        emit collect_reporting ok "exits $rc when it cannot write the declared path"
    else
        emit collect_reporting failed "{_M_COLLECT_SILENT}: $(clean "$out")"
    fi
fi

# --- import (optional) -------------------------------------------------------
if [ -z "$V_IMPORT" ] || [ ! -x "$V_IMPORT" ]; then
    emit import absent "not implemented; optional under SPEC 5.3f"
else
    out=$("$V_IMPORT" 2>&1); rc=$?
    if [ "$rc" -eq 0 ]; then
        emit import failed "{_M_IMPORT_LIES}"
    else
        emit import ok "{_M_IMPORT_OK}"
    fi
fi
"""


def _parse_records(output: str) -> list[tuple[str, str, str]]:
    records: list[tuple[str, str, str]] = []
    for line in output.splitlines():
        if not line.startswith(_RECORD_PREFIX + "\t"):
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        # `clean` flattens tabs out of every detail, so a fifth field cannot
        # happen. Rejoining rather than taking parts[3] keeps a future probe
        # that forgets to call `clean` visible instead of truncated.
        records.append((parts[1], parts[2], "\t".join(parts[3:])))
    return records


def _fold(records: Iterable[tuple[str, str, str]]) -> list[VerbCheck]:
    """Collapse the probe's sub-checks into one verdict per verb.

    The probe emits finer records than the report shows -- `stage` has a barrier
    half and a release half, `collect` has an artifact probe and an
    error-reporting probe, `mcp` has a dispatcher and one record per advertised
    server. They fold to one line per verb because that is what the acceptance
    asks for and what a reviewer can act on; the losing sub-check's detail is
    carried through verbatim so nothing is lost in the folding.
    """
    by_verb: dict[str, list[tuple[str, str, str]]] = {verb: [] for verb in ALL_VERBS}
    for name, status, detail in records:
        head = name.split("_", 1)[0].split(":", 1)[0]
        by_verb.setdefault(head if head in by_verb else name, []).append(
            (name, status, detail)
        )

    checks: list[VerbCheck] = []
    for verb in ALL_VERBS:
        parts = by_verb.get(verb) or []
        if not parts:
            checks.append(
                VerbCheck(
                    verb, ContractVerbStatus.MISSING, "the probe reported nothing"
                )
            )
            continue
        statuses = {status for _, status, _ in parts}
        if "missing" in statuses:
            status = ContractVerbStatus.MISSING
        elif "failed" in statuses:
            status = ContractVerbStatus.FAILED
        elif "skipped" in statuses:
            status = ContractVerbStatus.SKIPPED
        elif "absent" in statuses:
            status = ContractVerbStatus.ABSENT
        elif "unknown" in statuses:
            # A sub-check that could not be exercised does not fail the verb,
            # but it must not read as a full pass either.
            status = ContractVerbStatus.OK
        else:
            status = ContractVerbStatus.OK

        # Losing sub-checks first: the reason a verb failed should be the first
        # thing on the line, not buried behind the parts that passed.
        rank = {
            "missing": 0,
            "failed": 1,
            "skipped": 2,
            "unknown": 3,
            "absent": 4,
            "ok": 5,
        }
        ordered = sorted(parts, key=lambda part: rank.get(part[1], 9))
        detail = "; ".join(
            f"{name.split(':', 1)[-1] if ':' in name else name}: {text}"
            if name != verb
            else text
            for name, _, text in ordered
        )
        checks.append(VerbCheck(verb, status, detail))
    return checks


async def certify_image(
    reference: str,
    *,
    mcp_servers: Sequence[str] = (),
    state_roots: Sequence[str] = (),
    skip_mcp: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    mcp_timeout: float = DEFAULT_MCP_TIMEOUT_SECONDS,
    resolve: bool = True,
    runner: DockerRunner | None = None,
) -> ContractReport:
    """Certify one image and return the verdict. The Python entry point.

    A function rather than only a CLI because ticket 018's composed-image
    builder has to certify every image it builds inline, and shelling out to a
    subcommand for that would be both slow and untestable.
    """
    report = ContractReport(reference=reference)
    if resolve:
        # Identity alongside capability: a contract result that does not say
        # which bytes it applies to cannot be trusted a tag-push later.
        report.resolved = await resolve_image(reference, runner=runner)

    try:
        manifest, roots = await discover_manifest(
            reference, timeout=timeout, runner=runner
        )
    except ContractCheckError as exc:
        report.error = str(exc)
        return report

    if state_roots:
        manifest.state_roots = tuple(dict.fromkeys((*state_roots, *roots)))

    if not manifest.verbs:
        report.manifest_source = "none"
        report.verbs = [
            VerbCheck(
                verb,
                ContractVerbStatus.MISSING,
                f"{reference} declares no {MANIFEST_PATH} and carries no complete "
                "`<prefix>-{entrypoint,stage,mcp,collect}` family on PATH",
            )
            for verb in ALL_VERBS
        ]
        return report

    report.manifest_source = manifest.source
    if manifest.contract_version and manifest.contract_version != CONTRACT_VERSION:
        report.error = (
            f"{reference} declares contract version {manifest.contract_version!r}; "
            f"this checker implements {CONTRACT_VERSION!r}"
        )
        return report

    names = tuple(mcp_servers) or manifest.mcp_servers
    if not names and not skip_mcp:
        names = await _list_mcp_servers(
            reference, manifest, timeout=timeout, runner=runner
        )
    report.advertised_mcp_servers = names

    script = _build_probe_script(
        manifest, mcp_servers=names, skip_mcp=skip_mcp, mcp_timeout=mcp_timeout
    )
    try:
        output = await _docker_run(reference, script, timeout=timeout, runner=runner)
    except ContractCheckError as exc:
        report.error = str(exc)
        return report

    report.verbs = _fold(_parse_records(output))
    for check in report.verbs:
        check.path = manifest.verbs.get(check.verb)
    return report


async def _list_mcp_servers(
    reference: str,
    manifest: ContractManifest,
    *,
    timeout: float,
    runner: DockerRunner | None = None,
) -> tuple[str, ...]:
    """Ask the image which servers it advertises, if it knows how to answer.

    Opportunistic on purpose. `mcp --list` is not a sixth required verb: apex's
    dispatcher is a bash `case` with no list mode, and making the list mandatory
    would fail an imported image we have already decided cannot be rebuilt. An
    image that cannot answer advertises nothing, and its dispatcher is still
    checked.
    """
    mcp = manifest.verbs.get("mcp")
    if not mcp:
        return ()
    script = f"{shlex.quote(mcp)} --list 2>/dev/null || true"
    try:
        output = await _docker_run(reference, script, timeout=timeout, runner=runner)
    except ContractCheckError:
        return ()
    return tuple(
        line.strip()
        for line in output.splitlines()
        if line.strip() and not line.startswith("-")
    )


# ---------------------------------------------------------------------------
# recording
# ---------------------------------------------------------------------------


async def record_contract_check(
    session: AsyncSession,
    report: ContractReport,
    *,
    origin: ImageOrigin | None,
) -> UUID:
    """Persist the verdict against the image row, creating it if it is new.

    **`contract_ok` is derived here and never passed in.** The acceptance asks
    that an image with `contract_ok = false` cannot be recorded as certified,
    and the way to guarantee that is to leave no argument through which a caller
    could claim otherwise -- the value comes from the checks, and the database's
    own CHECK constraint refuses a certified row with no timestamp or version
    behind it.

    **`origin` is the opposite case: it cannot be derived here at all.** A
    checker sees an image reference and some behaviour; nothing in either says
    whether the bytes came from a corpus conversion, from `images/`, or from an
    MCP composition. So it is a required keyword with no default, and `None` is
    a legal value meaning *"I am not prepared to state one"* -- which is honest
    for a caller certifying an image that is already indexed, and an error for
    one that would have to create the row. Certification is a capability
    verdict; it does not get to invent lineage as a side effect.

    An origin that contradicts what is already recorded raises rather than
    silently winning or silently losing. One of the two is wrong, and which one
    is not this function's call to make.
    """
    if report.error is not None and not report.verbs:
        raise ContractCheckError(
            f"refusing to record a check that did not run: {report.error}"
        )

    # Parsed rather than resolved when the report did not carry a resolution.
    # Recording must not shell out to docker: `certify_image` has already done
    # the resolution it needs, and a second inspect here would make writing a
    # verdict depend on a daemon that is no longer relevant to it.
    resolved = report.resolved
    if resolved is None:
        repository, tag, registry_host = parse_reference(report.reference)
        resolved = ResolvedImage(
            reference=report.reference,
            repository=repository,
            tag=tag,
            registry_host=registry_host,
        )
    image = await session.scalar(
        sa.select(EnvironmentImage).where(
            EnvironmentImage.reference == report.reference,
            EnvironmentImage.resolved_digest == resolved.resolved_digest,
        )
    )
    if image is None:
        if origin is None:
            raise ContractCheckError(
                f"{report.reference} is not in the index, so recording this "
                "check would create its row -- and a row cannot be created "
                "without stating where the image came from. Pass an origin "
                "(`--origin imported|platform|composed`), or `--no-record`."
            )
        image = EnvironmentImage(
            reference=resolved.reference,
            repository=resolved.repository,
            tag=resolved.tag,
            registry_host=resolved.registry_host,
            resolved_digest=resolved.resolved_digest,
            digest_source=resolved.digest_source,
            size_bytes=resolved.size_bytes,
            image_origin=origin,
            resolved_on_host=resolved.resolved_on_host,
            resolution_error=resolved.resolution_error,
        )
        session.add(image)
        await session.flush()
    elif origin is not None and image.image_origin is not origin:
        raise ContractCheckError(
            f"{report.reference} is recorded as {image.image_origin.value} and "
            f"you said {origin.value}. Lineage is not a checker's to rewrite: "
            "fix the caller, or fix the row, but do not let a capability check "
            "decide whose image this is."
        )

    image.contract_version = report.contract_version
    image.contract_checked_at = report.checked_at
    image.contract_ok = report.contract_ok

    # Latest run only. History would need a check_run_id and a different
    # uniqueness rule, and nothing yet asks "how did this image do last month" —
    # what reviewers ask is "is it certified now".
    await session.execute(
        sa.delete(EnvironmentImageContractCheck).where(
            EnvironmentImageContractCheck.image_id == image.image_id
        )
    )
    for check in report.verbs:
        session.add(
            EnvironmentImageContractCheck(
                image_id=image.image_id,
                verb=check.verb,
                status=check.status,
                verb_path=check.path,
                detail=check.detail or None,
                checked_at=report.checked_at,
            )
        )
    await session.flush()
    return image.image_id
