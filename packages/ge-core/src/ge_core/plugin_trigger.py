"""What a triggered plugin's intake and the worker agree on: the notices it is handed,
the events it returns, and how a function a manifest names is found in the plugin."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast

from ge_core.run_plugins import Plugin, PluginManifestError, SignInSpec, entry_parts


@dataclass(frozen=True, slots=True)
class TriggerMessage:
    """One pulled Pub/Sub message: only a pointer for most sources, so an intake
    reads its own source to learn what is new."""

    attributes: Mapping[str, str]
    data: bytes


@dataclass(frozen=True, slots=True)
class StateEntry:
    """One value the plugin's intake stored, and when the worker last wrote it."""

    value: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class IssueRecord:
    """The latest run for one issue: whether it is unfinished, when it ended, what its
    `after` step reported, and the event key that started it."""

    running: bool
    ended_at: datetime | None
    outcome: Mapping[str, Any] | None
    event_key: str = ""


@dataclass(frozen=True, slots=True)
class TriggerContext:
    """What an intake may use: its plugin's stored state, as a snapshot, the project's
    id, a Google access token of the worker's own account (refreshed per call), and the
    latest run for each issue its events have named."""

    plugin: str
    project: str
    state: Mapping[str, StateEntry]
    token: Callable[[], str]
    issues: Mapping[str, IssueRecord] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TriggerEvent:
    """One verified event that starts a run: its key is unique within the plugin (a
    repeat starts nothing), its verdict is the run's input, and its issue, when it has
    one, is what several events about the same problem share."""

    key: str
    verdict: Mapping[str, Any]
    issue: str | None = None


@dataclass(frozen=True, slots=True)
class TriggerBatch:
    """What one intake call returns: the events to launch, and the state to store only
    once every one of them is launched (a source's cursor, for example)."""

    events: tuple[TriggerEvent, ...] = ()
    state: Mapping[str, str] = field(default_factory=dict)
    #: Seconds until the source can be read again when it cut this read short (a rate
    #: limit); the worker stores the state, waits, and has the same notices redelivered.
    retry_after: float | None = None


#: A plain function the worker runs in a thread: it may block on its source.
Intake = Callable[[TriggerContext, Sequence[TriggerMessage]], TriggerBatch]


@dataclass(frozen=True, slots=True)
class SlackPress:
    """One allowed press of a button on a run's Slack message: which button, who pressed
    it, the event row of the run it was on, and when that run ended."""

    action: str
    user: str
    analysis_id: str
    event_key: str
    verdict: Mapping[str, Any]
    issue: str | None
    outcome: Mapping[str, Any] | None
    ended_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SlackAnswer:
    """What the plugin made of a press: the line that replaces the buttons, an event to
    launch (a new run), and fields merged into the pressed run's stored outcome."""

    reply: str
    event: TriggerEvent | None = None
    outcome: Mapping[str, Any] = field(default_factory=dict)


#: A plain function the API runs in a thread for one press; it may call its source.
SlackAction = Callable[[TriggerContext, SlackPress], SlackAnswer]

#: `start(context, state)`: the provider's consent link, which returns `state`.
SignInStart = Callable[[TriggerContext, str], str]
#: `finish(context, code)`: store what the provider returned for the code.
SignInFinish = Callable[[TriggerContext, str], object]


@dataclass(frozen=True, slots=True)
class SourceCheck:
    """One thing a saved source needs in its provider (a label, a filter, a watch) and
    whether it is in place, with the reason when it is not."""

    name: str
    ok: bool
    detail: str = ""
    #: Detail the plugin allows Zero to show. Legacy details may include private errors.
    display_detail: str = ""


@dataclass(frozen=True, slots=True)
class SourceRow:
    """One source: its field values, and its checks as the provider reports them."""

    values: Mapping[str, Any]
    checks: tuple[SourceCheck, ...] = ()


@dataclass(frozen=True, slots=True)
class SourcesView:
    """The plugin's sources as Settings shows them; `needs_sign_in` when the stored
    sign-in lacks a permission saving them needs."""

    rows: tuple[SourceRow, ...]
    needs_sign_in: bool = False


@dataclass(frozen=True, slots=True)
class SourceSuggestion:
    """A source the plugin found that is not saved yet: the values it would fill in,
    and a line saying where it was seen."""

    values: Mapping[str, Any]
    detail: str = ""


@dataclass(frozen=True, slots=True)
class SourcesSaved:
    """What saving returned: the state to store (the list itself) and the new view."""

    state: Mapping[str, str]
    view: SourcesView


class SourceError(ValueError):
    """A source an admin entered cannot be saved; `field` names the input at fault."""

    def __init__(self, field: str, message: str) -> None:
        """Keep the field beside the message so the form can point at it."""
        super().__init__(message)
        self.field = field


#: `read(context)`: the saved sources with their checks.
SourcesRead = Callable[[TriggerContext], SourcesView]
#: `save(context, rows)`: check and apply the whole list, raising `SourceError`.
SourcesSave = Callable[[TriggerContext, Sequence[Mapping[str, Any]]], SourcesSaved]
#: `suggest(context)`: sources seen in the provider and not saved yet.
SourcesSuggest = Callable[[TriggerContext], Sequence[SourceSuggestion]]

#: State key a plugin writes to say when its trigger next needs renewing (UTC ISO).
RENEW_AT_KEY = "renew-at"
#: The `renew-at` of a plugin due now, stored as the database's time.
RENEW_NOW = "now"


@dataclass(frozen=True, slots=True)
class RenewResult:
    """What one `renew` call returned: state to store, and the error if it failed."""

    state: Mapping[str, str] = field(default_factory=dict)
    error: Exception | None = None


#: A plain function that keeps a trigger's watch alive; it returns state to keep
#: and any error, instead of raising, so state is stored either way.
Renew = Callable[[TriggerContext], RenewResult]

#: `refused(context, reason)`: run in a thread once for each new reason why the worker
#: could not launch the intake's events; it raises when the notice was not delivered.
Refused = Callable[[TriggerContext, str], object]


def subscription_path(project: str, base: str, deployment: str) -> str:
    """The subscription a deployment pulls for a trigger named *base*."""
    return f"projects/{project}/subscriptions/{base}-{deployment}"


def load_plugin_function(found: Plugin, entry: str) -> Callable[..., Any]:
    """The function *entry* (`<package folder>:<function>`) names, its package imported
    from the plugin folder under a name no other plugin's shares."""
    folder, function = entry_parts(entry)
    package = (found.folder / folder).resolve()
    where = hashlib.sha256(str(package).encode()).hexdigest()[:12]
    module_name = f"ge_plugin_intake_{found.name.replace('-', '_')}_{where}"
    module = sys.modules.get(module_name)
    if module is None:
        module_spec = importlib.util.spec_from_file_location(
            module_name,
            package / "__init__.py",
            submodule_search_locations=[str(package)],
        )
        if module_spec is None or module_spec.loader is None:
            raise PluginManifestError(f"{found.name}: cannot import {folder}")
        module = importlib.util.module_from_spec(module_spec)
        sys.modules[module_name] = module
        try:
            module_spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[module_name]
            raise
    found_function = getattr(module, function, None)
    if not callable(found_function):
        raise PluginManifestError(f"{found.name}: {folder} has no function {function}")
    return found_function


def load_intake(found: Plugin) -> Intake:
    """The intake function *found*'s manifest names."""
    spec = found.manifest.trigger
    if spec is None:
        raise PluginManifestError(f"{found.name}: the plugin has no trigger")
    return cast(Intake, load_plugin_function(found, spec.intake))


def load_renew(found: Plugin) -> Renew | None:
    """The renew function *found*'s trigger names, or None when it names none."""
    spec = found.manifest.trigger
    if spec is None or spec.renew is None:
        return None
    return cast(Renew, load_plugin_function(found, spec.renew))


def load_refused(found: Plugin) -> Refused | None:
    """The `refused` hook named in *found*'s trigger, or None when it names none."""
    spec = found.manifest.trigger
    if spec is None or spec.refused is None:
        return None
    return cast(Refused, load_plugin_function(found, spec.refused))


def load_slack_action(found: Plugin) -> SlackAction | None:
    """The function *found*'s `[slack]` table names to answer a press, or None."""
    spec = found.manifest.slack
    if spec is None:
        return None
    return cast(SlackAction, load_plugin_function(found, spec.action))


def sign_in_spec(found: Plugin, name: str | None = None) -> SignInSpec | None:
    """*found*'s `[[sign_ins]]` row *name*, or its first row when *name* is None."""
    rows = found.manifest.sign_ins
    if name is None:
        return rows[0] if rows else None
    return next((row for row in rows if row.name == name), None)


def load_sign_in(
    found: Plugin, name: str | None = None
) -> tuple[SignInStart, SignInFinish] | None:
    """The two functions sign-in *name* (else the first) names, or None if none."""
    spec = sign_in_spec(found, name)
    if spec is None:
        return None
    start = cast(SignInStart, load_plugin_function(found, spec.start))
    return start, cast(SignInFinish, load_plugin_function(found, spec.finish))


def google_token(credentials: Any) -> Callable[[], str]:
    """A token supplier over *credentials*, refreshed when it has expired."""

    def token() -> str:
        """A valid access token of the credentials' account."""
        if not credentials.valid:
            from google.auth.transport.requests import Request

            credentials.refresh(Request())
        return str(credentials.token)

    return token


def lazy_worker_token(account: str) -> Callable[[], str]:
    """A token supplier for the Batch worker *account*, impersonated on its first
    call, so a caller that never asks mints nothing; it blocks, so use a thread."""
    supplier: Callable[[], str] | None = None

    def token() -> str:
        """A valid access token of the worker account."""
        nonlocal supplier
        if supplier is None:
            from ge_core.gcp_batch.credentials import worker_credentials

            supplier = google_token(worker_credentials(account))
        return supplier()

    return token


@dataclass(frozen=True, slots=True)
class SourcesFunctions:
    """The functions *found*'s `[sources]` table names; `suggest` is optional."""

    read: SourcesRead
    save: SourcesSave
    suggest: SourcesSuggest | None


def load_sources(found: Plugin) -> SourcesFunctions | None:
    """The functions *found*'s `[sources]` table names, or None when it has none."""
    spec = found.manifest.sources
    if spec is None:
        return None
    return SourcesFunctions(
        cast(SourcesRead, load_plugin_function(found, spec.read)),
        cast(SourcesSave, load_plugin_function(found, spec.save)),
        cast(SourcesSuggest, load_plugin_function(found, spec.suggest))
        if spec.suggest
        else None,
    )
