"""In-app plugins: folders under `packages/plugins/` whose `plugin.toml` declares
targets, skill folder, inputs and report; a second plugin is just a new folder."""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, cast
from uuid import UUID, uuid5

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from ge_core.bundle import skill_reference
from ge_core.conversation_tools import OPERATIONS
from ge_core.enclosing import enclosing
from ge_core.file_digest import sha256_file
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    encode_layer_manifest,
)
from ge_core.models.service_providers import SERVICE_PROVIDERS, ServiceProvider
from ge_core.pinned_clis import plugin_harnesses
from ge_core.ports.storage import ObjectStorage

# This pure core contract keeps manifest editability and candidate scope identical;
# it has no API, worker, registry or orchestration dependencies.
from ge_core.skill_refinement import EDITABLE_PROSE_SUFFIXES, is_normalized_relative

MANIFEST_NAME = "plugin.toml"
#: The worker's list of a run's stored files, inside the inputs folder; the job reads
#: and scrubs each one (`plugin_exec.stage_run_files`) and removes the list.
RUN_FILES_LIST = "run-files.json"
#: Run files read and scrubbed at once.
STAGE_CONCURRENCY = 16

#: Where `plugins_root` looks below a checkout or the image's `/app`.
_PLUGINS_RELATIVE = Path("packages") / "plugins"
#: The folder under the plugins root holding components several skills bake
#: (`SkillSpec.shared`); it has no `plugin.toml`, so it never loads as a plugin.
SHARED_FOLDER = "shared"

#: The analysis targets a plugin may accept (`ge_api.analysis_targets.AnalysisTarget`).
TargetKind = Literal["round", "run_group", "jobs", "comparison", "refinement", "event"]
#: The one role a plugin with no `[[roles]]` runs in: its single pick, kept in
#: `plugin_settings`, with the gateway route a run froze for it.
DEFAULT_ROLE = "default"
#: A job's grader, when its judge spends a saved API key on the gateway.
JUDGE_ROLE = "judge"
SEAT_ROLE_PREFIX = "seat/"
REFINEMENT_ROLE_PREFIX = "refinement/"


def seat_role(seat_name: str) -> str:
    """Name a job seat outside the slash-free plugin role namespace."""
    return f"{SEAT_ROLE_PREFIX}{seat_name}"


def refinement_role(role: str) -> str:
    """Name a refinement job's role outside the slash-free plugin role namespace."""
    return f"{REFINEMENT_ROLE_PREFIX}{role}"


def seat_model_alias(route_id: UUID) -> str:
    """The name a seat's virtual key serves in a job launched for a hub, which
    translates it; a team that runs as an ordinary task asks for its real model."""
    return f"ge-seat-{route_id}"


def role_route_id(run_id: UUID, role: str) -> UUID:
    """The id the gateway knows a run's *role* route by: the run's own for the default
    role, so a one-role run keeps its key names, and one derived per role otherwise."""
    return run_id if role == DEFAULT_ROLE else uuid5(run_id, role)


def plugin_run_workflow_id(analysis_id: UUID | str) -> str:
    """The one workflow that runs an analysis's plugin."""
    return f"plugin-run/{analysis_id}"


def plugins_root() -> Path | None:
    """`GE_PLUGINS_ROOT`, else the checkout's (or image's `/app`) `packages/plugins`;
    not in `ge_core.config`, whose bytes the runner contract hashes."""
    configured = os.environ.get("GE_PLUGINS_ROOT", "").strip()
    if configured:
        return Path(configured)
    return enclosing(_PLUGINS_RELATIVE, Path.cwd(), Path(__file__).resolve().parents[4])


class PluginManifestError(ValueError):
    """A plugin folder whose manifest cannot be used, named by its folder."""


#: `<package folder in the plugin>:<function>`, how a manifest names a function.
ENTRY_PATTERN = r"^[A-Za-z0-9_][A-Za-z0-9_./-]*:[A-Za-z_][A-Za-z0-9_]*$"


def entry_parts(entry: str) -> tuple[str, str]:
    """The package folder and the function an `ENTRY_PATTERN` entry names."""
    package, _, function = entry.partition(":")
    return package, function


class _Strict(BaseModel):
    """Manifest tables refuse unknown keys, so a typo fails at load."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class SkillSpec(_Strict):
    """The folder the agent installs: `entry` at its root, `include` and the `shared`
    components (folders under the plugins root's `shared/`) beside it."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    entry: str
    include: tuple[str, ...] = ()
    shared: tuple[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")], ...] = ()
    editable: tuple[str, ...] = ()

    @property
    def folders(self) -> tuple[str, ...]:
        """Every folder baked beside the entry, relative to the plugin folder: each
        include, then each shared component as `../shared/<name>`."""
        return (*self.include, *(f"../{SHARED_FOLDER}/{name}" for name in self.shared))

    @model_validator(mode="after")
    def inside_the_plugin(self) -> SkillSpec:
        """`entry` and each include stay under the plugin folder; only `shared`
        reaches beside it, so a repository's manifest bakes no file outside both."""
        if not all(map(is_normalized_relative, (self.entry, *self.include))):
            raise ValueError(
                "skill entry and include must be normalized relative paths"
            )
        return self

    @model_validator(mode="after")
    def one_baked_name(self) -> SkillSpec:
        """Each folder bakes at its own name, so two of one name would collide."""
        names = [PurePosixPath(folder).name for folder in self.folders]
        if len(set(names)) != len(names):
            raise ValueError("skill include and shared folders need distinct names")
        return self

    @model_validator(mode="after")
    def editable_prose(self) -> SkillSpec:
        """Only normalized prose paths may be offered for generated revisions."""
        for value in self.editable:
            if not is_normalized_relative(value) or not value.endswith(
                EDITABLE_PROSE_SUFFIXES
            ):
                raise ValueError("editable skill files must be normalized prose paths")
        return self


class InputSpec(_Strict):
    """The stored skill layer's inputs subfolder, staged at `$HOME/<folder>` outside
    every CLI's skill folder, and which names are left out."""

    folder: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    omit_suffixes_from: str


class InputIntegritySpec(_Strict):
    """One staged input whose pre-agent digest a plugin's final check requires."""

    target: TargetKind
    path: str = Field(pattern=r"^[A-Za-z0-9._/-]+$")
    max_bytes: int = Field(gt=0, strict=True)
    environment_variable: str = Field(pattern=r"^GE_[A-Z][A-Z0-9_]*_SHA256$")

    @model_validator(mode="after")
    def safe_path(self) -> InputIntegritySpec:
        """Accept only a normalized relative path beneath staged inputs."""
        if (
            not self.path
            or "\\" in self.path
            or any(part in ("", ".", "..") for part in self.path.split("/"))
        ):
            raise ValueError(
                "input integrity path must be a normalized relative file path"
            )
        return self


#: The file every run's report page opens on, at the root of its report.
REPORT_ENTRY = "SUMMARY.md"


class ReportSpec(_Strict):
    """The folder the plugin writes in the run's HOME, and the files the app records."""

    folder: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    exclude: tuple[str, ...] = ()
    files: tuple[str, ...]
    dirs: tuple[str, ...] = ()
    #: File names starting with one of these are never recorded (a plugin's drafts).
    omit_prefixes: tuple[str, ...] = ()
    #: The plugin's own completeness check, run from a fresh skill copy after the agent
    #: exits; `{skill_dir}` and `{out}` are filled in, and a non-zero exit fails it.
    check: tuple[str, ...] = ()
    prepare_check: tuple[str, ...] = ()
    input_integrity: InputIntegritySpec | None = None

    @model_validator(mode="after")
    def valid_preparation(self) -> ReportSpec:
        """Preparation requires a final check and nonempty argv elements."""
        if self.prepare_check and (
            not self.check or any(not part.strip() for part in self.prepare_check)
        ):
            raise ValueError(
                "prepare_check requires a check and nonempty argv elements"
            )
        if self.input_integrity is not None and not self.check:
            raise ValueError("input integrity requires a final check")
        return self


class FindingsSpec(_Strict):
    """Which report files the app keeps as rows after filing; each is optional, so a
    plugin declares only what it writes, and a new analyst needs no code."""

    #: A csv with one line per attempt, in the columns `analysis_findings` reads.
    attempts: str | None = None
    #: A json object whose `misses` list holds one row per miss.
    misses: str | None = None
    #: A json object with `suggestions` and `verdicts` lists, as `plugin_inputs` stages.
    suggestions: str | None = None


class ClaudePluginPin(_Strict):
    """A Claude Code plugin a role's session gets, as Harbor ships one: its skills
    flattened into `~/.claude/skills/` from one pinned commit the image fetched."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    repo: str = Field(pattern=r"^https://github\.com/[\w.-]+/[\w.-]+\.git$")
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    #: The plugin's skills folder inside the repository.
    skills: str = "skills"

    @model_validator(mode="after")
    def skills_inside_repo(self) -> ClaudePluginPin:
        """The skills folder is a normalized path inside the fetched repository."""
        if not is_normalized_relative(self.skills):
            raise ValueError(f"plugin {self.name!r}: skills must be a relative path")
        return self


class RoleSpec(_Strict):
    """One pick a run makes beside its others: a name, and the harnesses it may run on
    (none listed means any harness that runs plugins)."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    harnesses: tuple[str, ...] = ()
    #: A path in the previous role's report folder: this role runs only if that role
    #: wrote it, and its text is this role's prompt. None runs after one that ran.
    prompt_file: str | None = None
    #: Claude Code plugins whose skills this role's session gets, on any harness.
    claude_plugins: tuple[ClaudePluginPin, ...] = ()
    #: A file in the plugin folder placed as the session's `~/.claude/settings.json`.
    claude_settings: str | None = None
    #: The role whose agent uses this pick as a subagent's model; such a role never
    #: runs on its own, and its model, gateway and key reach that role's env.
    serves: str | None = None
    #: Extra HOME trace globs kept beside the CLI's own traces, masked.
    traces: tuple[str, ...] = ()

    @model_validator(mode="after")
    def normalized_role_paths(self) -> RoleSpec:
        """Role-relative paths (`prompt_file`, `claude_settings`, and `traces` globs)
        must be normalized relative paths."""
        if self.prompt_file is not None and not is_normalized_relative(
            self.prompt_file
        ):
            raise ValueError(
                f"role {self.name!r}: prompt_file must be a normalized relative path"
            )
        if self.claude_settings is not None and not is_normalized_relative(
            self.claude_settings
        ):
            raise ValueError(
                f"role {self.name!r}: claude_settings must be a normalized "
                "relative path"
            )
        for pattern in self.traces:
            if not is_normalized_relative(pattern):
                raise ValueError(
                    f"role {self.name!r}: trace glob {pattern!r} must be a normalized "
                    "relative path"
                )
        return self

    @model_validator(mode="after")
    def known_harnesses(self) -> RoleSpec:
        """A role names only harnesses that run plugins, so a typo fails at load."""
        unknown = [name for name in self.harnesses if name not in plugin_harnesses()]
        if unknown:
            raise ValueError(f"role {self.name!r} names unknown harnesses {unknown}")
        return self


class ServiceCredentialSpec(_Strict):
    """A named slot for one of the owner's vault credentials."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    title: str = Field(min_length=1)
    service: str

    @field_validator("service")
    @classmethod
    def known_service(cls, service: str) -> str:
        """The slot uses a service registered in the vault."""
        if service not in SERVICE_PROVIDERS:
            raise ValueError(f"unknown credential service {service!r}")
        return service

    @property
    def provider(self) -> ServiceProvider:
        """The vault definition for this slot."""
        return SERVICE_PROVIDERS[self.service]


class InstructionSpec(_Strict):
    """The agent's instruction template, and how each target kind is named to it."""

    template: str
    target: dict[TargetKind, str]


class ConversationSpec(_Strict):
    """What a conversational plugin's chat shows and the operations its agent has."""

    evidence: bool = True
    operations: tuple[str, ...] = ()
    tool_description: str = ""

    @model_validator(mode="after")
    def known_operations(self) -> ConversationSpec:
        """A manifest lists registered operations and describes them to the agent."""
        unknown = [name for name in self.operations if name not in OPERATIONS]
        if unknown:
            raise ValueError(f"unknown operations {unknown}")
        if self.operations and not self.tool_description:
            raise ValueError("a plugin with operations needs a tool_description")
        return self


class TriggerSpec(_Strict):
    """What starts a run with no click: the Pub/Sub subscription the worker pulls, and
    the plugin's own intake that turns each notice into verified `event` targets."""

    #: The subscription's base name; a deployment pulls `<subscription>-<deployment>`.
    subscription: str = Field(pattern=r"^[a-z][a-z0-9-]{2,200}$")
    #: `<package folder in the plugin>:<function>`, for example `src/intake:ingest`.
    intake: str = Field(pattern=ENTRY_PATTERN)
    #: A source whose watch expires (Gmail's lasts 7 days) names the keepalive the
    #: worker calls before `renew-at`; a push source that never expires names none.
    renew: str | None = Field(default=None, pattern=ENTRY_PATTERN)
    #: Called once for each new reason why the worker cannot launch the intake's events,
    #: so an admin learns why they are held (STA-446).
    refused: str | None = Field(default=None, pattern=ENTRY_PATTERN)

    @property
    def package(self) -> str:
        """The intake's package folder, relative to the plugin folder."""
        return entry_parts(self.intake)[0]

    @property
    def function(self) -> str:
        """The intake function's name in that package."""
        return entry_parts(self.intake)[1]


class SlackSpec(_Strict):
    """Buttons on the plugin's Slack messages: who may press them, and the plugin's own
    function that answers a press (`ge_core.plugin_trigger.SlackAction`)."""

    #: Slack user ids, for example `U0123ABCD`; a press by anyone else does nothing.
    allowed_users: tuple[str, ...] = Field(min_length=1)
    action: str = Field(pattern=ENTRY_PATTERN)

    @field_validator("allowed_users")
    @classmethod
    def _slack_ids(cls, users: tuple[str, ...]) -> tuple[str, ...]:
        """Each entry is a Slack user id, never a name or an address."""
        for user in users:
            if not re.fullmatch(r"[UW][A-Z0-9]{4,20}", user):
                raise ValueError(f"{user!r} is not a Slack user id")
        return users


class SignInSpec(_Strict):
    """One sign-in an admin makes or replaces from the card (`[[sign_ins]]`): `start`
    builds the provider's consent link, `finish` stores what it returns."""

    #: The path segment (`/sign-in/<name>`); the first row also keeps `/sign-in`.
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,30}$")
    #: The button's words on the card, such as "Sign in to GitHub".
    title: str = Field(min_length=1, max_length=60)
    start: str = Field(pattern=ENTRY_PATTERN)
    finish: str = Field(pattern=ENTRY_PATTERN)
    #: Renew the trigger's watch after this sign-in (a mailbox sign-in does).
    renews: bool = False

    @model_validator(mode="after")
    def not_the_callback(self) -> SignInSpec:
        """`callback` is the first row's return path, so no row may be named it."""
        if self.name == "callback":
            raise ValueError("a sign-in may not be named 'callback'")
        return self


class SourceField(_Strict):
    """One field of a source as the Settings form shows it: text, a list of texts, or
    a yes/no flag."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    label: str = Field(min_length=1)
    kind: Literal["text", "list", "flag"] = "text"
    required: bool = False
    help: str = ""


class SourcesSpec(_Strict):
    """Sources an admin edits in Settings: one source's fields, the field naming it,
    and the read, suggest and save functions (`ge_core.plugin_trigger`)."""

    title: str = Field(min_length=1)
    key: str
    fields: tuple[SourceField, ...] = Field(min_length=1)
    read: str = Field(pattern=ENTRY_PATTERN)
    save: str = Field(pattern=ENTRY_PATTERN)
    suggest: str | None = Field(default=None, pattern=ENTRY_PATTERN)

    @model_validator(mode="after")
    def keyed_by_a_required_field(self) -> SourcesSpec:
        """Field names are unique, and the key is one of them and always filled."""
        names = [item.name for item in self.fields]
        if len(set(names)) != len(names):
            raise ValueError("source field names repeat")
        key = next((item for item in self.fields if item.name == self.key), None)
        if key is None or not key.required or key.kind != "text":
            raise ValueError("a source's key is one of its required text fields")
        return self


class StepSpec(_Strict):
    """Trusted code the run calls in the job, outside the agents' sandbox: `before` runs
    ahead of the first role and `after` once the roles are done; each is optional."""

    before: str | None = Field(default=None, pattern=ENTRY_PATTERN)
    after: str | None = Field(default=None, pattern=ENTRY_PATTERN)

    @model_validator(mode="after")
    def names_a_function(self) -> StepSpec:
        """A step with neither function would do nothing."""
        if self.before is None and self.after is None:
            raise ValueError("a step names before or after")
        return self


class ResourcesSpec(_Strict):
    """What a `gcpbatch` plugin's VM must hold, named as Harbor's `[environment]`; the
    lane picks its family's cheapest type that holds it, as for a task (`sized_for`)."""

    cpus: int = Field(default=0, ge=0)
    memory_mb: int = Field(default=0, ge=0)


#: What only a run inside the app reads, so an external plugin's manifest names none.
_RUN_ONLY = (
    "conversational",
    "conversation",
    "lane",
    "targets",
    "agent_timeout_sec",
    "resources",
    "skill",
    "inputs",
    "report",
    "findings",
    "instruction",
    "trigger",
    "slack",
    "sign_ins",
    "sources",
    "step",
)


class PluginManifest(_Strict):
    """One `plugin.toml`; a conversational or external plugin has no run contract."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    title: str = Field(min_length=1)
    version: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1)
    conversational: bool = False
    conversation: ConversationSpec = ConversationSpec()
    #: The app holds this plugin's pick and hands it to a runner outside the app (a
    #: workflow asks for it); nothing here launches it.
    external: bool = False
    #: An external plugin whose runner takes the pick of the person it runs for: each
    #: saves their own, whoever the switch lets in, and it may have several roles.
    own_picks: bool = False
    targets: tuple[TargetKind, ...] = ()
    #: Each role's time limit; an external plugin's runner sets its own, so it has none.
    agent_timeout_sec: int = Field(default=0, ge=0)
    #: Where a run's job runs: the Cloud Run job, or a whole Batch VM (`gcpbatch`) for a
    #: role that needs Docker, a database or hours (`adapters/batch_plugin_jobs.py`).
    lane: Literal["cloud-run", "gcpbatch"] = "cloud-run"
    #: The Batch VM's need; none runs on the lane's own type and boot disk.
    resources: ResourcesSpec | None = None
    #: The skill the app installs for a run; an external plugin's runner holds its own.
    skill: SkillSpec | None = None
    inputs: InputSpec | None = None
    report: ReportSpec | None = None
    findings: FindingsSpec | None = None
    instruction: InstructionSpec | None = None
    #: Each pick a run makes, in order; the first role's CLI runs the plugin. None
    #: declared is one implicit role (`DEFAULT_ROLE`).
    roles: tuple[RoleSpec, ...] = ()
    service_credentials: tuple[ServiceCredentialSpec, ...] = ()
    trigger: TriggerSpec | None = None
    slack: SlackSpec | None = None
    sign_ins: tuple[SignInSpec, ...] = ()
    sources: SourcesSpec | None = None
    step: StepSpec | None = None

    @model_validator(mode="after")
    def external_contract(self) -> PluginManifest:
        """A plugin the app runs needs a skill and a time limit; an external one
        declares its picks and nothing a run inside the app would read."""
        # Review note: `own_picks` without `external` is not refused. Only a manifest in
        # this repository could say it, and a review alone adds no check (Code 14).
        if not self.external:
            if self.skill is None:
                raise ValueError("a plugin the app runs needs [skill]")
            if self.agent_timeout_sec <= 0:
                raise ValueError("agent_timeout_sec must be greater than 0")
            return self
        # A field with a default (`lane`) counts only when the manifest names it.
        declared = [
            name
            for name in _RUN_ONLY
            if name in self.model_fields_set and getattr(self, name)
        ]
        if declared:
            raise ValueError(
                f"an external plugin runs outside the app, so it has no {declared[0]}"
            )
        if len(self.roles) != 1 and not (self.own_picks and self.roles):
            raise ValueError("an external plugin has one role: its runner's pick")
        return self

    @model_validator(mode="after")
    def declared_service_credentials(self) -> PluginManifest:
        """Each external own-picks credential slot has its own name."""
        slots = self.service_credentials
        if slots and not (self.external and self.own_picks):
            raise ValueError(
                "service credentials require an external plugin with own picks"
            )
        if len({slot.name for slot in slots}) != len(slots):
            raise ValueError("service credential slot names must be unique")
        return self

    @model_validator(mode="after")
    def declared_roles(self) -> PluginManifest:
        """Role names are unique, only a one-shot plugin has more than one pick, and the
        first role, which starts the run, has no prompt file to wait for."""
        names = [role.name for role in self.roles]
        if len(set(names)) != len(names):
            raise ValueError("role names must be unique")
        if self.roles and self.conversational:
            raise ValueError("a conversational plugin has one pick, not roles")
        if self.roles and self.roles[0].prompt_file is not None:
            raise ValueError("the first role starts the run, so it has no prompt_file")
        for role in self.roles:
            if role.serves is None:
                continue
            if role.serves == role.name or role.serves not in names:
                raise ValueError(f"role {role.name!r} serves no other role here")
            if role is self.roles[0] or role.prompt_file is not None or role.traces:
                raise ValueError(f"role {role.name!r} serves a role: it never starts")
            if next(r for r in self.roles if r.name == role.serves).serves is not None:
                raise ValueError(f"role {role.name!r} serves a role that never starts")
        return self

    @model_validator(mode="after")
    def resources_size_a_vm(self) -> PluginManifest:
        """Only a Batch VM is sized from `[resources]`; Cloud Run keeps its template."""
        if self.resources is not None and self.lane != "gcpbatch":
            raise ValueError('[resources] sizes a VM, so it needs lane = "gcpbatch"')
        return self

    @model_validator(mode="after")
    def stepped_one_shot(self) -> PluginManifest:
        """A step runs in a one-shot plugin's job; a conversational plugin has none."""
        if self.step is not None and self.conversational:
            raise ValueError("a conversational plugin has no step")
        return self

    @model_validator(mode="after")
    def report_records_its_entry(self) -> PluginManifest:
        """A one-shot plugin's report opens on its entry file, so it must record one."""
        if (
            not self.conversational
            and self.report is not None
            and (
                REPORT_ENTRY not in self.report.files
                or REPORT_ENTRY.startswith(self.report.omit_prefixes)
            )
        ):
            raise ValueError(f"[report] must record {REPORT_ENTRY}")
        return self

    @model_validator(mode="after")
    def run_contract(self) -> PluginManifest:
        """A one-shot plugin needs what a run reads and writes."""
        complete = self.targets and self.inputs and self.report and self.instruction
        if not (self.conversational or self.external) and not complete:
            raise ValueError(
                "a one-shot plugin needs targets, inputs, report and instruction"
            )
        return self

    @model_validator(mode="after")
    def recorded_findings(self) -> PluginManifest:
        """Rows come only from files the report records."""
        spec = self.findings
        named = (spec.attempts, spec.misses, spec.suggestions) if spec else ()
        files = self.report.files if self.report else ()
        unrecorded = [name for name in named if name and name not in files]
        if unrecorded:
            raise ValueError(f"findings name unrecorded files: {unrecorded}")
        return self

    @model_validator(mode="after")
    def triggered_event_target(self) -> PluginManifest:
        """A trigger starts `event` runs, so the plugin reads them and is one-shot."""
        if self.trigger is not None and (
            self.conversational or "event" not in self.targets
        ):
            raise ValueError("a trigger needs a one-shot plugin that reads events")
        if self.slack is not None and self.trigger is None:
            raise ValueError(
                "Slack buttons act on a triggered run, so they need a trigger"
            )
        if self.sign_ins and self.trigger is None:
            raise ValueError(
                "a sign-in keeps its state with the trigger, so it needs a trigger"
            )
        names = [row.name for row in self.sign_ins]
        if len(names) != len(set(names)):
            raise ValueError("two sign-ins share a name")
        if self.sources is not None and self.trigger is None:
            raise ValueError("sources feed a trigger, so they need a trigger")
        return self

    @model_validator(mode="after")
    def declared_integrity_target(self) -> PluginManifest:
        """The digest declaration must apply to a supported plugin target."""
        integrity = self.report.input_integrity if self.report else None
        if integrity is not None and integrity.target not in self.targets:
            raise ValueError("input integrity target is not supported by this plugin")
        return self


@dataclass(frozen=True, slots=True)
class Plugin:
    """A loaded plugin: its manifest plus the resolved paths the manifest names."""

    manifest: PluginManifest
    folder: Path
    #: The skill's entry file; None for an external plugin, which ships no skill.
    skill_file: Path | None
    skill_folders: tuple[Path, ...]
    omit_suffixes: tuple[str, ...]
    template: str

    @property
    def name(self) -> str:
        """The plugin's name, as rows and job configs key it."""
        return self.manifest.name

    @property
    def version(self) -> str:
        """The plugin's version, recorded on each analysis it produces."""
        return self.manifest.version

    @property
    def targets(self) -> tuple[str, ...]:
        """The analysis target kinds the plugin reads."""
        return self.manifest.targets

    @property
    def role_names(self) -> tuple[str, ...]:
        """The plugin's roles in order; the implicit one if none is declared."""
        return tuple(role.name for role in self.manifest.roles) or (DEFAULT_ROLE,)

    @property
    def skill(self) -> SkillSpec:
        """The skill folder spec; only a plugin the app runs has one."""
        if self.manifest.skill is None:
            raise PluginManifestError(f"{self.name}: no skill")
        return self.manifest.skill

    @property
    def skill_entry(self) -> Path:
        """The skill's entry file; only a plugin the app runs has one."""
        if self.skill_file is None:
            raise PluginManifestError(f"{self.name}: no skill")
        return self.skill_file

    @property
    def inputs(self) -> InputSpec:
        """The input staging spec; only a plugin with a run contract reaches a run."""
        if self.manifest.inputs is None:
            raise PluginManifestError(f"{self.name}: no input staging")
        return self.manifest.inputs

    @property
    def report(self) -> ReportSpec:
        """The report spec; only a plugin with a run contract reaches a run."""
        if self.manifest.report is None:
            raise PluginManifestError(f"{self.name}: no report")
        return self.manifest.report

    def records(self, inside: str) -> bool:
        """Whether *inside* (a path in the report folder) is part of the report."""
        report = self.report
        top = inside.split("/", 1)[0]
        listed = inside in report.files or ("/" in inside and top in report.dirs)
        return listed and not PurePosixPath(inside).name.startswith(
            report.omit_prefixes
        )

    def instruction(
        self,
        kind: str,
        ids: list[str],
        *,
        model: str,
        skill_dir: str,
        out: str,
        inputs: str | None = None,
    ) -> str:
        """The agent's instruction for a *kind* target over *ids*, with the skill
        installed at *skill_dir* and the report written to *out*."""
        if self.manifest.instruction is None:
            raise PluginManifestError(f"{self.name}: no instruction")
        forms = cast("Mapping[str, str]", self.manifest.instruction.target)
        form = forms[kind]
        target = " ".join(form.format(id=item) for item in ids)
        return self.template.format(
            skill=self.skill.name,
            target=target,
            model=model,
            skill_dir=skill_dir,
            inputs=inputs
            if inputs is not None
            else f"{skill_dir}/{self.inputs.folder}",
            out=out,
        )


def _inside(folder: Path, relative: str, name: str) -> Path:
    """*relative* resolved under *folder*; a path that escapes it is refused, as is one
    reached through *folder* itself being a link (a linked `shared/` root)."""
    path = (folder / relative).resolve()
    # Review (a linked plugin folder now refuses its includes) does not hold: that
    # link escapes the plugins root just as a linked `shared/` does, and no plugin
    # folder in the tree or images is one.
    if not path.is_relative_to(folder.parent.resolve() / folder.name):
        raise PluginManifestError(f"{name}: {relative!r} is outside the plugin folder")
    return path


def _load(folder: Path) -> Plugin:
    """Read and check one plugin folder."""
    name = folder.name
    try:
        raw = tomllib.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
        manifest = PluginManifest.model_validate(raw)
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as exc:
        raise PluginManifestError(f"{name}: {exc}") from exc
    if manifest.name != name:
        raise PluginManifestError(f"{name}: manifest names {manifest.name!r}")
    if manifest.skill is None:
        return Plugin(manifest, folder, None, (), (), "")
    entry = _inside(folder, manifest.skill.entry, name)
    if not entry.is_file():
        raise PluginManifestError(
            f"{name}: skill entry {manifest.skill.entry} is missing"
        )
    shared = folder.parent / SHARED_FOLDER
    folders = (
        *(_inside(folder, path, name) for path in manifest.skill.include),
        *(_inside(shared, part, name) for part in manifest.skill.shared),
    )
    missing = [path.name for path in folders if not path.is_dir()]
    if missing:
        raise PluginManifestError(f"{name}: skill folders {missing} are missing")
    for relative in manifest.skill.editable:
        parts = PurePosixPath(relative).parts
        source = (
            entry
            if relative == "SKILL.md"
            else next(
                (
                    path.joinpath(*parts[1:])
                    for path in folders
                    if path.name == parts[0]
                ),
                None,
            )
        )
        if source is None or not source.is_file():
            raise PluginManifestError(
                f"{name}: editable file {relative!r} is not shipped"
            )
    if manifest.trigger is not None:
        entries = {
            "intake": manifest.trigger.intake,
            "renew": manifest.trigger.renew,
            "refused": manifest.trigger.refused,
        }
        if manifest.slack is not None:
            entries["slack action"] = manifest.slack.action
        for row in manifest.sign_ins:
            entries[f"sign-in {row.name} start"] = row.start
            entries[f"sign-in {row.name} finish"] = row.finish
        if manifest.sources is not None:
            entries["sources read"] = manifest.sources.read
            entries["sources save"] = manifest.sources.save
            entries["sources suggest"] = manifest.sources.suggest
        # Packages only, as for every other trigger, Slack and sign-in entry: no
        # plugin code is imported here, and a misnamed function fails when called.
        for role, function_entry in entries.items():
            if function_entry is None:
                continue
            where = entry_parts(function_entry)[0]
            if not (_inside(folder, where, name) / "__init__.py").is_file():
                raise PluginManifestError(
                    f"{name}: trigger {role} {where} is not a package"
                )
    for which, declared in (
        ("before", manifest.step.before if manifest.step else None),
        ("after", manifest.step.after if manifest.step else None),
    ):
        if declared is not None:
            package = _inside(folder, entry_parts(declared)[0], name)
            if not (package / "__init__.py").is_file():
                raise PluginManifestError(
                    f"{name}: step {which} {entry_parts(declared)[0]} is not a package"
                )
    if manifest.inputs is None or manifest.instruction is None:
        return Plugin(manifest, folder, entry, folders, (), "")
    rules = _inside(folder, manifest.inputs.omit_suffixes_from, name)
    try:
        fetch_rules = tomllib.loads(rules.read_text(encoding="utf-8"))
        suffixes = fetch_rules["archive_suffixes"]
    except (OSError, tomllib.TOMLDecodeError, KeyError) as exc:
        raise PluginManifestError(
            f"{name}: no archive_suffixes in {rules.name}"
        ) from exc
    unnamed = [
        kind for kind in manifest.targets if kind not in manifest.instruction.target
    ]
    if unnamed:
        raise PluginManifestError(f"{name}: no instruction form for targets {unnamed}")
    template = _inside(folder, manifest.instruction.template, name)
    try:
        text = template.read_text(encoding="utf-8")
    except OSError as exc:
        raise PluginManifestError(f"{name}: no instruction template: {exc}") from exc
    suffixes = tuple(str(suffix) for suffix in suffixes)
    return Plugin(manifest, folder, entry, folders, suffixes, text)


def load_plugins(root: Path) -> tuple[Plugin, ...]:
    """Every plugin under *root*, by folder name; a bad manifest fails the load."""
    if not root.is_dir():
        return ()
    return tuple(
        _load(folder)
        for folder in sorted(root.iterdir())
        if (folder / MANIFEST_NAME).is_file()
    )


def plugin(name: str, root: Path) -> Plugin:
    """The plugin called *name* under *root*."""
    found = next((item for item in load_plugins(root) if item.name == name), None)
    if found is None:
        raise PluginManifestError(f"no plugin named {name!r} in {root}")
    return found


def _shipped(path: str) -> bool:
    """Whether a file under a skill folder ships: compiled and hidden files do not."""
    parts = path.split("/")
    return not (
        "__pycache__" in parts
        or path.endswith(".pyc")
        or any(part.startswith(".") for part in parts)
    )


def file_entry(path: str, source: Path) -> LayerEntry:
    """A file's layer entry, its digest streamed rather than read whole."""
    hexdigest, size = sha256_file(source)
    return LayerEntry(path, f"sha256:{hexdigest}", size, mode=REGULAR_MODE)


def version_file(version: str) -> bytes:
    """The bytes of the `VERSION` file a baked skill carries."""
    return f"{version}\n".encode()


def _version_file(found: Plugin) -> bytes:
    """The bytes of the `VERSION` file a staged skill carries."""
    return version_file(found.version)


def parse_skill_manifest(text: str) -> tuple[SkillSpec, str] | None:
    """The `[skill]` table and version in `plugin.toml` text; None without a skill."""
    try:
        raw = tomllib.loads(text)
        return SkillSpec.model_validate(raw["skill"]), str(raw["version"])
    except (tomllib.TOMLDecodeError, KeyError, ValidationError):
        return None


def skill_layout(
    spec: SkillSpec, listing: Callable[[str], Iterable[str]]
) -> dict[str, str | None]:
    """Each file a baked skill holds, by path in its folder, mapped to its source path
    under the plugin folder (None for `VERSION`); *listing* names one folder's files."""
    layout: dict[str, str | None] = {"SKILL.md": spec.entry}
    for folder in spec.folders:
        for relative in listing(folder):
            # Review (PR 1447, two folders of one name) does not hold: `one_baked_name`
            # refuses a manifest whose includes and shared components share a name, so
            # no baked path is written twice.
            if _shipped(relative):
                name = PurePosixPath(folder).name
                layout[f"{name}/{relative}"] = f"{folder}/{relative}"
    layout["VERSION"] = None
    return layout


def _disk_layout(found: Plugin) -> dict[str, str | None]:
    """`skill_layout` of the plugin folder as it sits on disk; a link is refused."""

    def listing(folder: str) -> list[str]:
        """The files under one of the skill's folders, relative to it."""
        root = found.folder / folder
        files = [p for p in root.rglob("*") if p.is_file() or p.is_symlink()]
        if links := [p for p in files if p.is_symlink()]:
            raise PluginManifestError(f"{found.name}: skill file is a link: {links[0]}")
        return [p.relative_to(root).as_posix() for p in files]

    return skill_layout(found.skill, listing)


def copy_skill(found: Plugin, dest: Path) -> None:
    """Lay the skill out at *dest* as `publish_skill` stores it, without inputs."""
    dest.mkdir(parents=True)
    for baked, source in _disk_layout(found).items():
        if source is not None:
            (dest / baked).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(found.folder / source, dest / baked)
    (dest / "VERSION").write_bytes(_version_file(found))


def published_skill_files(found: Plugin) -> tuple[str, ...]:
    """The paths *found*'s skill folder holds once published (`skill_layout`); none
    for an external plugin, which ships no skill."""
    return tuple(_disk_layout(found)) if found.manifest.skill is not None else ()


async def publish_skill(
    found: Plugin, storage: ObjectStorage, inputs: Sequence[LayerEntry] = ()
) -> str:
    """Store the plugin's skill folder in *storage* as an overlay, with *inputs*
    (entries already stored there) under its inputs folder; returns its reference."""
    name = found.skill.name
    # Review (PR 1447, empty include folders dropped) does not hold: git tracks no empty
    # folder, and every tracked plugin folder holds a shipped file; the folders left out
    # are untracked `__pycache__` ones, which `copy_skill` no longer bakes either.
    folders = {name: LayerEntry(name, directory=True)}
    files = []
    for baked, origin in _disk_layout(found).items():
        if origin is None:
            continue
        path, disk = f"{name}/{baked}", found.folder / origin
        entry = file_entry(path, disk)
        if baked != "SKILL.md" and disk.stat().st_mode & 0o111:
            entry = replace(entry, mode=EXECUTABLE_MODE)
        files.append((entry, disk))
        for parent in PurePosixPath(path).parents:
            if str(parent) != ".":
                folders.setdefault(str(parent), LayerEntry(str(parent), directory=True))
    entries = list(folders.values())
    for entry, source in files:
        assert entry.digest is not None
        await storage.put_file(source, expected_digest=entry.digest)
        entries.append(entry)
    if inputs:
        under = f"{name}/{found.inputs.folder}"
        folders = {under: LayerEntry(under, directory=True)}
        for entry in inputs:
            for parent in PurePosixPath(entry.path).parents:
                if str(parent) != ".":
                    path = f"{under}/{parent}"
                    folders.setdefault(path, LayerEntry(path, directory=True))
            relocated = replace(entry, path=f"{under}/{entry.path}")
            if entry.directory:
                folders[relocated.path] = relocated
            else:
                entries.append(relocated)
        entries.extend(folders[path] for path in sorted(folders))
    version = _version_file(found)
    stored = await storage.put_bytes(version)
    entries.append(
        LayerEntry(f"{name}/VERSION", stored.digest, len(version), mode=REGULAR_MODE)
    )
    manifest = await storage.put_bytes(
        encode_layer_manifest(sorted(entries, key=lambda entry: entry.path)),
        content_type=CONTENT_TYPE,
    )
    return skill_reference(manifest.digest, name)
