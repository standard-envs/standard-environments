"""Bring-your-own credentials -- the vault's vocabulary (SPEC 5.3c, D14, R14).

Two enums and one function, and the function is the reason the enums exist.

`CredentialProvider` and `CredentialKind` are enums rather than text because
this pair decides two things a free-text column cannot be trusted with: which
billing tier a run lands in (`CredentialSource`, and therefore whether its
output may be delivered) and which licensing posture applies (R24: an Anthropic
OAuth token may drive `claude-code` and nothing else). A string here is a wrong
answer that looks like an answer.

**`env_for` is read off Harbor's declarations, never invented.** Harbor already
implements per-agent credential handling and the whole BYO story is "collect
the credential, pass the right env vars into the run" (SPEC 5.3c). The mapping
below cites the source for every variable it sets:

    harbor/agents/installed/claude_code.py:49    api_key_envs
    harbor/agents/installed/claude_code.py:1607  OAuth token precedence
    harbor/agents/installed/codex.py:1301        CODEX_AUTH_JSON_PATH / _FORCE_
    apex-agents/<task>/task.toml [verifier.env]  CODEX_AUTH_JSON_B64, ...
    rewardkit/agents.py:218-225                  the codex judge's login branch

**Materialisation also says what to *unset*.** Harbor's `claude_code` prefers
an API key when both it and `CLAUDE_CODE_OAUTH_TOKEN` are present, so an OAuth
run must remove `ANTHROPIC_API_KEY`. It must not use `CLAUDE_FORCE_OAUTH=1` to
do that: Harbor treats every `*AUTH*` value as scrub material, and the one-byte
value corrupts every digit 1 in captured result files. An inherited variable
is exactly as dangerous as a wrong one, which is why
`CredentialMaterial` carries `unset` beside `env` rather than trusting
dictionary order.

**A pair we cannot materialise raises rather than guesses.** Gemini's
subscription terms are unresearched (SPEC 5.3c, and 102 marks it `unknown`), so
storing a Google OAuth credential is allowed -- the vault records what a user
asserts -- and *running* with one is refused by name. The alternative, picking
some plausible variable, produces a run that fails inside a container with no
way to tell why.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from ge_core.credentials.grok_session import (
    GrokSessionInvalid,
    grok_session_entry,
    grok_trial_session,
)
from ge_core.models.market import CredentialSource

if TYPE_CHECKING:
    from ge_core.pinned_clis import PluginRun

__all__ = [
    "ADMIN_KEY_REASON",
    "ANTIGRAVITY_REQUIRED_SCOPES",
    "AGENT_CREDENTIAL_FILES",
    "DEFAULT_SUBSCRIPTION_MAX_CONCURRENCY",
    "EXPIRY_WARNING_WINDOW",
    "PROVIDER_CREDENTIAL_ENV_NAMES",
    "PROVIDER_ENV_SURFACE",
    "SIGN_IN_EXPIRY",
    "SUBSCRIPTION_MAX_CONCURRENCY_DEFAULTS",
    "CredentialHealth",
    "AgentCredentialFile",
    "CredentialKind",
    "CredentialMaterial",
    "CredentialNotMaterialisable",
    "CredentialProvider",
    "CredentialRole",
    "CredentialShapeRejected",
    "agent_secret",
    "conflicting_variables",
    "credential_source_for",
    "env_for",
    "health_of",
    "muse_login_expiry",
    "provider_display_name",
    "reject_kind_without_a_path",
    "reject_wrong_antigravity_token",
    "reject_wrong_cursor_login",
    "reject_wrong_grok_session",
    "reject_wrong_muse_login",
    "subscription_max_concurrency_default",
    "usable_kinds_for",
]


@dataclass(frozen=True, slots=True)
class AgentCredentialFile:
    """One runner-owned file credential consumed by a specific harness."""

    harness: str
    blob_env: str
    filename: str
    path_env: str
    superseded_env: tuple[str, ...]


AGENT_CREDENTIAL_FILES = (
    AgentCredentialFile(
        harness="codex",
        blob_env="CODEX_AUTH_JSON",
        filename="codex-auth.json",
        path_env="CODEX_AUTH_JSON_PATH",
        superseded_env=("CODEX_AUTH_JSON", "CODEX_AUTH_JSON_B64"),
    ),
    AgentCredentialFile(
        harness="antigravity-cli",
        blob_env="AGY_AUTH_JSON",
        filename="agy-auth.json",
        path_env="AGY_AUTH_JSON_PATH",
        superseded_env=("AGY_AUTH_JSON",),
    ),
    AgentCredentialFile(
        harness="grok-build",
        blob_env="GROK_AUTH_JSON",
        filename="grok-auth.json",
        path_env="GROK_AUTH_JSON_PATH",
        superseded_env=("GROK_AUTH_JSON",),
    ),
    AgentCredentialFile(
        harness="cursor-cli",
        blob_env="CURSOR_AUTH_JSON",
        filename="cursor-auth.json",
        path_env="CURSOR_AUTH_JSON_PATH",
        superseded_env=("CURSOR_AUTH_JSON",),
    ),
    AgentCredentialFile(
        harness="muse-code",
        blob_env="MUSE_AUTH_JSON",
        filename="muse-auth.json",
        path_env="MUSE_AUTH_JSON_PATH",
        superseded_env=("MUSE_AUTH_JSON",),
    ),
)


class CredentialProvider(StrEnum):
    """Whose credential this is.

    The initial providers come from SPEC 5.3c's licensing table; OpenRouter is
    added by ADR-0003. Deliberately *not* "every provider Harbor's agent roster
    can reach": an entry here is a claim
    that we know which env vars satisfy it and what its terms permit, and a
    provider we cannot say that about must not be offerable (102's `unknown`
    state).
    """

    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    GOOGLE = "google"
    OPENROUTER = "openrouter"
    CHEAPERINFERENCE = "cheaperinference"
    #: An OpenAI-compatible key, gateway-routed like CheaperInference (460);
    #: a new member also needs its `ALTER TYPE credential_provider` migration.
    DEEPSEEK = "deepseek"
    #: Google's Antigravity CLI (`agy`), which Harbor's `antigravity-cli` agent
    #: and rewardkit's `agy` judge both drive.
    #:
    #: **Its own provider rather than a Google credential kind**, deliberately.
    #: Three facts separate them and any one of them would be enough. The
    #: credential is an Antigravity OAuth token minted by a browser sign-in
    #: against an Antigravity subscription -- not a Gemini API key and not a
    #: Google Cloud identity, and its terms are the ones the *principal* holds,
    #: not the unresearched Gemini subscription terms that keep
    #: `(GOOGLE, OAUTH_SUBSCRIPTION)` refused below. It is consumed through
    #: `AGY_*` variables that no Google-provider agent reads. And the rows
    #: already stored as `google`/`oauth_subscription` were registered under a
    #: pair this file refuses to materialise; quietly redefining what they mean
    #: would make an existing credential runnable without anybody re-consenting
    #: to it.
    ANTIGRAVITY = "antigravity"
    #: xAI's `grok` CLI signed in with `grok login`: a session file that grok-build
    #: reads from `~/.grok/auth.json`, refreshed by the platform alone (ADR-0008).
    XAI = "xai"
    #: Cursor's CLI. An API key is `CURSOR_API_KEY`; a browser login is the JSON
    #: `agent login` writes, seeded at `~/.config/cursor/auth.json` on Linux.
    CURSOR = "cursor"
    #: Meta's Muse Code CLI takes a `META_API_KEY` or the `muse login` auth.json Harbor
    #: seeds from `MUSE_AUTH_JSON_PATH`. Review finding shown invalid (no save-time
    #: probe): no Meta probe endpoint is recorded yet, so, like the other native
    #: API-key providers, it is shape-checked at save and live-checked at run.
    META = "meta"
    #: A user-run model server reached through the gateway (ticket 144). Never a
    #: vault row: the endpoint owns its secrets, so `env_for` refuses every kind.
    SELF_HOSTED = "self_hosted"
    #: A compute credential (`COMPUTE_PROVIDERS`): it starts a run's machines on
    #: the user's own account and `env_for` never hands it to an agent or judge.
    HUGGINGFACE = "huggingface"


#: The name a person would recognise, keyed by provider id.
#:
#: The wire value stays the lower-case `StrEnum` member (`"antigravity"`,
#: `"openrouter"`) -- that is a contract other services parse and R14/102
#: never asked to change it. This is a separate, purely cosmetic table for the
#: one place that *does* want a human label: a default `label` at
#: registration time, so a credential a caller registered without naming
#: reads "OpenRouter" rather than whatever the client happened to send (or,
#: worse, a leftover debug string that pre-dates this table -- the reason it
#: exists is exactly that a production database was found with a row named
#: after the run that created it).
PROVIDER_DISPLAY_NAMES: dict[CredentialProvider, str] = {
    CredentialProvider.ANTHROPIC: "Anthropic",
    CredentialProvider.OPENAI: "OpenAI",
    CredentialProvider.GOOGLE: "Google",
    CredentialProvider.OPENROUTER: "OpenRouter",
    CredentialProvider.CHEAPERINFERENCE: "CheaperInference",
    CredentialProvider.DEEPSEEK: "DeepSeek",
    CredentialProvider.ANTIGRAVITY: "Antigravity",
    CredentialProvider.XAI: "xAI",
    CredentialProvider.CURSOR: "Cursor",
    CredentialProvider.META: "Meta",
    CredentialProvider.SELF_HOSTED: "Self-hosted server",
    CredentialProvider.HUGGINGFACE: "Hugging Face",
}


def provider_display_name(provider: CredentialProvider) -> str:
    """The human-recognisable name for *provider* (falls back to its id).

    The fallback matters the day a `CredentialProvider` member is added here
    without an entry in `PROVIDER_DISPLAY_NAMES` -- a missing label degrades
    to the wire value rather than raising, matching how the web catalog's
    `providerLabel` treats an unknown provider.
    """
    return PROVIDER_DISPLAY_NAMES.get(provider, provider.value)


class CredentialRole(StrEnum):
    """What a credential is doing *in one run* (ticket 101, R24, R27).

    **A trial needs two credentials, not one, and that is the corpus's shape
    rather than an edge case.** Every apex task is judged: the agent
    authenticates to drive the harness, and then rewardkit invokes the rubric's
    judge, which authenticates separately and often to a different provider.
    R24 is the same fact stated as policy -- users hold both an Anthropic
    credential (Claude only via claude-code) and a Codex one (which can drive
    any model, and is what the judge runs on).

    A single `credential_id` on a job therefore cannot express a run. Verified
    by running one: the agent authenticated fine, then rewardkit fell through
    to the rubric's default `openai/gpt-5-mini` and died on
    `Missing credentials ... OPENAI_API_KEY`, because nothing carried the
    second one.

    Two members rather than an open-ended list because two is what a Harbor
    trial actually has. A third arrives as an enum member and a row, not as a
    schema redesign -- which is the point of making this a role rather than a
    pair of columns.
    """

    #: Drives the harness. Determined from Harbor's native agent declaration.
    AGENT = "agent"
    #: Runs the verifier's judge. Never inferable from the agent, because it is
    #: the *rubric* that names the judge model.
    JUDGE = "judge"


class CredentialKind(StrEnum):
    """Which credential this is: one of the two run paths (R24, R27), or an admin key.

    OAuth is the *primary* path, not the fallback: it is materially cheaper
    than API billing for Gemini, Claude, and Codex, which is what makes the
    onboarding lever in D14 actually lower a barrier. R27 has users supplying
    both, so this is a per-credential property rather than a per-user mode.
    """

    #: An OAuth token or token bundle from a subscription the user already
    #: pays for. `claude setup-token` output; a Codex `auth.json`.
    OAUTH_SUBSCRIPTION = "oauth_subscription"
    #: The user's own provider API key, billed per token. Also what LiteLLM
    #: needs for the judge half of a run (R27).
    API_KEY = "api_key"
    #: An organization admin key: it reads the org's billing for Check usage and
    #: cannot call a model, so `env_for` has no path for it and no run uses it.
    #: Review: `credential_source_for` still says `byo_api_key` for it; every run
    #: path refuses it first, so no run reads that source.
    ADMIN_KEY = "admin_key"


#: How long before expiry a credential starts warning.
#:
#: A day, because that is roughly the gap between "I could rotate this when I
#: next sit down" and "my run died halfway through". The window exists so the
#: settings page can say *before* the failure rather than after it -- a
#: credential that goes from green to a failed run with nothing in between is a
#: page that only reports history.
EXPIRY_WARNING_WINDOW = timedelta(hours=24)


class CredentialHealth(StrEnum):
    """Whether this credential will work right now, and if not, why not.

    **Derived on every read, never stored.** Two of these values change with
    nothing writing to the row -- a token expires by the clock, and an
    `unsupported` pair becomes usable the day somebody verifies that provider's
    terms and adds a mapping. A stored boolean would be stale in both
    directions, and stale in the dangerous direction half the time.

    `unknown` is a real state and is deliberately not merged into `valid`. What
    we store is an OAuth token with an expiry the *provider* controls; when we
    have no `expires_at` -- a raw API key, or an OAuth bundle whose expiry we
    could not read -- the honest answer is that we have not checked, not that
    it is fine. It is still offered for runs, because refusing every credential
    we cannot date would refuse every API key.
    """

    VALID = "valid"
    EXPIRING_SOON = "expiring_soon"
    EXPIRED = "expired"
    REVOKED = "revoked"
    #: No verified env mapping for this provider/kind pair (SPEC 5.3c owes the
    #: per-provider licensing research; Gemini is the live case).
    UNSUPPORTED = "unsupported"
    #: No expiry recorded and no live verification performed.
    UNKNOWN = "unknown"


def health_of(
    provider: CredentialProvider,
    kind: CredentialKind,
    *,
    expires_at: datetime | None,
    revoked_at: datetime | None = None,
    now: datetime | None = None,
) -> CredentialHealth:
    """The credential's health, in precedence order.

    Revoked beats expired beats unsupported: a revoked credential is not
    interesting for the reason an unsupported one is, and reporting the
    downstream problem when the upstream one already settles it sends someone
    to fix the wrong thing.

    Pure and takes `now` so a test can sit either side of a boundary without
    sleeping. Lives in `ge_core` rather than in the API's read model because
    the run path asks the same question before it launches, and two answers to
    "is this credential alive" is one answer too many.
    """
    moment = now or datetime.now(UTC)
    if revoked_at is not None:
        return CredentialHealth.REVOKED
    if expires_at is not None:
        if expires_at <= moment:
            # Review (2026-11-19), shown invalid: this deferred registry import
            # matches the other model-local imports and adds no import-time cycle.
            from ge_core.credentials.oauth_refresh import SUBSCRIPTION_REFRESH

            if (provider, kind) in SUBSCRIPTION_REFRESH:
                return CredentialHealth.EXPIRING_SOON
            return CredentialHealth.EXPIRED
        if kind not in usable_kinds_for(provider):
            return CredentialHealth.UNSUPPORTED
        if expires_at - moment <= EXPIRY_WARNING_WINDOW:
            return CredentialHealth.EXPIRING_SOON
        return CredentialHealth.VALID
    if kind not in usable_kinds_for(provider):
        return CredentialHealth.UNSUPPORTED
    return CredentialHealth.UNKNOWN


#: The health states a run may proceed under.
#:
#: `unknown` is in the set and `expiring_soon` is too, which is the whole point
#: of having five values rather than a boolean: neither is a reason to refuse a
#: run, and both are a reason to say something on the settings page.
RUNNABLE_HEALTH = frozenset(
    {
        CredentialHealth.VALID,
        CredentialHealth.EXPIRING_SOON,
        CredentialHealth.UNKNOWN,
    }
)


def conflicting_variables(
    materials: Iterable[CredentialMaterial],
) -> frozenset[str]:
    """Variables one role needs absent that another role needs present.

    **Some role pairs cannot be composed at all, and composing them anyway is
    how a run silently authenticates on the wrong credential.** An Anthropic
    OAuth agent requires `ANTHROPIC_API_KEY` absent; an Anthropic API-key judge
    requires it
    present. There is no environment satisfying both, so any composition is a
    choice about which role loses -- made silently, discovered as "the model
    refused", and billed to whichever credential happened to survive.

    Returning the names rather than a bool because the refusal has to say which
    variable is contested; "your credentials conflict" sends someone to guess.
    """
    materials = list(materials)
    contested: set[str] = set()
    for index, material in enumerate(materials):
        others = materials[:index] + materials[index + 1 :]
        for other in others:
            contested |= material.unset & set(other.env)
    return frozenset(contested)


def credential_source_for(kind: CredentialKind) -> CredentialSource:
    """The billing tier a run using *kind* records (SPEC 5.3c's three rows).

    A function rather than a dict comprehension inline at the call site,
    because this is the join between the vault and 013's `credential_source`
    column -- the value that decides delivery eligibility. Getting it wrong in
    one of two places would mean a BYO run recorded as platform-metered, which
    is the failure 013's migration note spends four paragraphs avoiding.
    """
    return (
        CredentialSource.BYO_OAUTH
        if kind is CredentialKind.OAUTH_SUBSCRIPTION
        else CredentialSource.BYO_API_KEY
    )


def _gateway_only(provider: CredentialProvider) -> bool:
    """Whether only the LiteLLM control plane may consume this key (460); the
    provider table imports this module, so it is read at call time."""
    from ge_core.models.model_providers import gateway_only_credential_providers

    return provider in gateway_only_credential_providers()


def _compute_kinds(provider: CredentialProvider) -> frozenset[CredentialKind]:
    """The kinds *provider* accepts as a compute credential, empty for a model
    provider; the compute table imports this module, so it is read at call time."""
    from ge_core.models.compute_providers import compute_credential_kinds

    return compute_credential_kinds(provider)


def _task_secret_kinds(provider: CredentialProvider) -> frozenset[CredentialKind]:
    """The kinds *provider* accepts as a task secret; the task-secret table imports
    this module, so it is read at call time."""
    from ge_core.models.task_secrets import task_secret_kinds

    return task_secret_kinds(provider)


#: Why no run uses an admin key: OpenAI answers 401 "Missing scopes: model.request".
ADMIN_KEY_REASON = "an admin key reads billing and cannot call a model"

#: Why `env_for` refuses every compute credential, whatever its kind.
_COMPUTE_REASON = (
    "a compute credential starts a run's machines and is never given to an "
    "agent or judge"
)


#: Suggested concurrent-trial cap per subscription (provider, kind) (429);
#: an absent pair uses `DEFAULT_SUBSCRIPTION_MAX_CONCURRENCY`.
SUBSCRIPTION_MAX_CONCURRENCY_DEFAULTS: dict[
    tuple[CredentialProvider, CredentialKind], int
] = {}

#: The default for every subscription pair not named above.
DEFAULT_SUBSCRIPTION_MAX_CONCURRENCY = 2


def subscription_max_concurrency_default(
    provider: CredentialProvider, kind: CredentialKind
) -> int:
    """The launcher's pre-filled cap for a subscription credential; callers
    check `kind is CredentialKind.OAUTH_SUBSCRIPTION` first."""
    return SUBSCRIPTION_MAX_CONCURRENCY_DEFAULTS.get(
        (provider, kind), DEFAULT_SUBSCRIPTION_MAX_CONCURRENCY
    )


class CredentialNotMaterialisable(Exception):
    """No verified env-var mapping exists for this provider/kind pair.

    Raised at run time, never at registration time. The vault stores what a
    user asserts; this is the point where "we do not know how to use it" has to
    be said out loud instead of producing a run that fails in a container.
    """

    #: Why one particular pair has no mapping, where "unresearched" is wrong.
    #:
    #: The default reason -- unresearched subscription terms -- is right for
    #: Gemini and would be a lie about `agy`, whose API-key path was not left
    #: unexamined but measured absent. A refusal that misstates its own cause
    #: sends someone to research terms that would not help.
    _REASONS = {
        (
            "antigravity",
            "api_key",
        ): (
            "the Antigravity CLI has no API-key or service-account path at "
            "all -- only an OAuth token file (harbor's antigravity_cli.py: "
            "216-231) -- so there is no key for this pair to carry"
        ),
        **{
            ("self_hosted", kind): (
                "a self-hosted server is registered as an endpoint and reached "
                "through the platform gateway, never as a vault credential "
                "(ticket 144)"
            )
            for kind in (candidate.value for candidate in CredentialKind)
        },
    }

    def __init__(self, provider: CredentialProvider, kind: CredentialKind) -> None:
        self.provider = provider
        self.kind = kind
        #: True when the path was *measured absent*, not merely unresearched.
        #:
        #: The difference decides whether the vault may store the credential at
        #: all. "Terms unresearched" is a fact about us, and SPEC 5.3c's
        #: deliberate answer is to store what the user asserts and refuse the
        #: run -- a Gemini OAuth token becomes usable the day somebody reads
        #: the licence, with no re-registration. "No such path exists" is a
        #: fact about the provider and no amount of research changes it, so
        #: storing one only defers an inevitable failure to launch time.
        compute_kinds = _compute_kinds(provider)
        # A compute provider's kinds are its registry row's: any other kind has no path.
        self.measured_absent = (provider.value, kind.value) in self._REASONS or (
            bool(compute_kinds) and kind not in compute_kinds
        )
        reason = self._REASONS.get(
            (provider.value, kind.value),
            ADMIN_KEY_REASON
            if kind is CredentialKind.ADMIN_KEY
            else _COMPUTE_REASON
            if compute_kinds
            else "its subscription terms are unresearched (SPEC 5.3c), so a run "
            "under it would be a guess about someone else's licence",
        )
        super().__init__(
            f"no verified credential mapping for {provider.value}/{kind.value}; "
            f"{reason}"
        )


#: OAuth scopes the Antigravity CLI's own sign-in flow requests.
#:
#: Read off a live `agy` sign-in URL, not from documentation: `agy` uses OAuth
#: client `1071006060591-tmhssin2h21lcre235vtolojh4g403ep` with redirect URI
#: `https://antigravity.google/oauth-callback`, and the three scopes below are
#: the Antigravity-specific ones in that request. No Gemini CLI token carries
#: them, because Gemini CLI is a different OAuth client asking for different
#: scopes.
ANTIGRAVITY_REQUIRED_SCOPES: frozenset[str] = frozenset(
    {
        "https://www.googleapis.com/auth/aicode",
        "https://www.googleapis.com/auth/cclog",
        "https://www.googleapis.com/auth/experimentsandconfigs",
    }
)


class CredentialShapeRejected(ValueError):
    """The value cannot be what its provider/kind pair requires.

    Distinct from `CredentialNotMaterialisable`, which is about a pair we have
    no mapping for. This is a pair we do support, holding something that
    demonstrably is not it.
    """


def usable_kinds_for(provider: CredentialProvider) -> frozenset[CredentialKind]:
    """Which kinds this provider has a real path for.

    Derived by asking `env_for` -- the one authority on whether a pair can be
    turned into an environment -- rather than restating a table beside it.
    `health_of` already probes the same way, so this adds a caller, not a
    second source of truth.
    """
    usable: set[CredentialKind] = {
        *_compute_kinds(provider),
        *_task_secret_kinds(provider),
    }
    if _gateway_only(provider):
        usable.add(CredentialKind.API_KEY)
    for candidate in CredentialKind:
        try:
            env_for(provider, candidate, "probe-value-never-a-secret")
        except CredentialNotMaterialisable:
            continue
        except ValueError:
            pass  # the path exists; it refused the placeholder as material
        usable.add(candidate)
    return frozenset(usable)


def reject_kind_without_a_path(
    provider: CredentialProvider, kind: CredentialKind
) -> None:
    """Refuse a pair whose path was measured absent, at registration.

    **Only measured-absent pairs, never merely unresearched ones.** Storing a
    Google OAuth token is deliberate (SPEC 5.3c): the vault records what a user
    asserts, `health_of` reports `unsupported`, and the row becomes usable the
    day somebody reads the licence -- with no re-registration. Refusing it here
    would throw away that design to catch a different problem.

    `agy` is the different problem. It has no API-key path at all, so an
    `antigravity`/`api_key` row is storable, reports `unsupported` forever, and
    is never advertised by the roster -- a credential that exists only to fail.
    Registration is where a person is present to be told which kinds work.
    """
    try:
        env_for(provider, kind, "probe-value-never-a-secret")
    except ValueError:
        return  # the path exists; it refused the placeholder as material
    except CredentialNotMaterialisable as exc:
        if not exc.measured_absent:
            return
        usable = usable_kinds_for(provider)
        offered = ", ".join(sorted(item.value for item in usable)) or "none"
        raise CredentialShapeRejected(
            f"{provider.value} has no {kind.value} path: {exc}. "
            f"Register it as: {offered}."
        ) from None


def reject_wrong_antigravity_token(secret: str) -> None:
    """Refuse a Google OAuth token that `agy` cannot possibly authenticate with.

    **The failure this prevents is silent and expensive.** Harbor's adapter
    uploads whatever `AGY_AUTH_JSON_PATH` names to
    `~/.gemini/antigravity-cli/antigravity-oauth-token` verbatim, doing no
    conversion and no validation. Hand it the wrong Google credential and `agy`
    does not error -- it falls through to interactive browser sign-in and waits.
    Inside a trial container there is nobody to sign in, so the run burns its
    timeout and returns a generic failure with nothing pointing at the
    credential. Measured, not imagined: pointing `agy` at
    `~/.gemini/oauth_creds.json` printed an `accounts.google.com` URL,
    waited 60s, and exited `status=ERROR`.

    `~/.gemini/oauth_creds.json` is the specific trap, because it is a Google
    OAuth file, in the same directory tree, that a person would reasonably
    reach for. It belongs to Harbor's *`gemini-cli`* agent
    (`GEMINI_OAUTH_CREDS_PATH` / `GEMINI_FORCE_OAUTH`), which is a different
    harness reading a different file.

    **A necessary condition, deliberately not a sufficient one.** We have no
    specimen of a valid `agy` token to match against, so anything unparseable
    or without a `scope` field passes: rejecting what we cannot judge would
    refuse valid credentials to catch invalid ones, which is the wrong trade
    for the only auth path this harness has. What is checked is the one thing
    that cannot be faked -- a token issued to a different OAuth client cannot
    carry Antigravity's scopes.

    Never puts the secret, or any part of it, in the exception.
    """
    try:
        document = json.loads(secret)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
        return
    if not isinstance(document, dict):
        return
    scope = document.get("scope")
    if not isinstance(scope, str) or not scope:
        return

    granted = set(scope.split())
    # DISPROVEN as a rejection rule (2026-08-26): the principal's
    # cloud-platform-scoped ~/.gemini/oauth_creds.json was refused here, and
    # `agy models` then authenticated with that exact file. agy *requests*
    # its three extra scopes at browser sign-in but does not require them on
    # API calls, so their absence proves nothing. cloud-platform is the one
    # scope every working specimen carries; a token without it has no path
    # to any Google API agy talks to.
    if "https://www.googleapis.com/auth/cloud-platform" in granted:
        return
    if ANTIGRAVITY_REQUIRED_SCOPES & granted:
        return
    raise CredentialShapeRejected(
        "this Google OAuth token carries neither the cloud-platform scope "
        "nor any Antigravity sign-in scope, so `agy` cannot authenticate "
        "with it. Sign in with `agy` (or `python -m "
        "harbor.agents.installed.antigravity_login`) and register the token "
        "file it writes."
    )


def reject_wrong_cursor_login(secret: str) -> None:
    """Refuse anything but the JSON `agent login` writes, which carries accessToken."""
    # Review (2026-11-17), shown invalid: a refresh token is not required. The platform
    # does not rotate this login, unlike grok, so a file with only accessToken is usable
    # until that token dies and the owner uploads again.
    try:
        document = json.loads(secret)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
        raise CredentialShapeRejected(
            "this is not a Cursor login file; upload ~/.cursor/auth.json, "
            "or register a Cursor API key"
        ) from None
    token = document.get("accessToken") if isinstance(document, dict) else None
    if not isinstance(token, str) or not token:
        raise CredentialShapeRejected(
            "this Cursor login file has no accessToken; upload the auth.json "
            "that `agent login` writes, or register an API key"
        )


def reject_wrong_grok_session(secret: str) -> None:
    """Refuse anything but a `grok login` session the platform can refresh: the vault
    rotates it every six hours, so a file without a refresh token dies by evening."""
    try:
        _, _, entry = grok_session_entry(secret)
    except GrokSessionInvalid as exc:
        raise CredentialShapeRejected(
            f"{exc}: upload the ~/.grok/auth.json that `grok login` writes"
        ) from None
    if not isinstance(entry.get("refresh_token"), str) or not entry["refresh_token"]:
        raise CredentialShapeRejected(
            "this grok session has no refresh token, so it expires within six hours; "
            "upload the ~/.grok/auth.json that `grok login` writes"
        )


def _muse_meta_entry(secret: str) -> dict[str, object] | None:
    """`providers.meta` of a `muse login` auth.json, or None when the JSON lacks it;
    raises ValueError, TypeError or RecursionError when *secret* is unreadable JSON."""
    document = json.loads(secret)
    providers = document.get("providers") if isinstance(document, dict) else None
    entry = providers.get("meta") if isinstance(providers, dict) else None
    return entry if isinstance(entry, dict) else None


def reject_wrong_muse_login(secret: str) -> None:
    """Refuse anything but a `muse login` auth.json whose `providers.meta` has an oauth
    `mechanism` and an `access_token`, the fields Muse's launcher reads."""
    try:
        entry = _muse_meta_entry(secret) or {}
    except (TypeError, ValueError, RecursionError):
        raise CredentialShapeRejected(
            "this is not a Muse Code sign-in; upload the auth.json `muse login` "
            "writes, or register a Meta API key"
        ) from None
    if entry.get("mechanism") != "oauth":
        raise CredentialShapeRejected(
            'this auth.json has no providers.meta mechanism "oauth"; upload the '
            "file `muse login` writes, or register a Meta API key"
        )
    token = entry.get("access_token")
    if not isinstance(token, str) or not token:
        raise CredentialShapeRejected(
            "this Muse Code sign-in has no access_token; sign in again with "
            "`muse login` and upload its auth.json"
        )
    # Review (require `expires_at` at save) does not hold: Meta's launcher reads it as
    # optional (`muse-launcher.sh` line 506), so requiring it would refuse a file the
    # CLI accepts; a file without one is stored with an unknown expiry.


def muse_login_expiry(secret: str) -> datetime | None:
    """When a `muse login` sign-in's token expires, from its Unix-seconds `expires_at`;
    None when the file or the field is unreadable."""
    # Review (key the expiry off a refresh token) does not hold: Meta documents no
    # refresh for this file and its launcher reads only `access_token` and `expires_at`,
    # so a sign-in lasts one token lifetime, as the Settings guide says (#2453).
    try:
        entry = _muse_meta_entry(secret) or {}
    except (TypeError, ValueError, RecursionError):
        return None
    raw = entry.get("expires_at")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    try:
        return datetime.fromtimestamp(raw, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


#: The expiry reader of each sign-in the platform cannot refresh but whose file states
#: an expiry; refreshable pairs read theirs from `SUBSCRIPTION_REFRESH`.
#: Review (refuse a sign-in with too little life left for the run) does not hold: a
#: run's length is unknown at launch and no incident sets a floor (Code rule 12), so a
#: sign-in is refused once its expiry passes, as the Settings guide says.
SIGN_IN_EXPIRY: Mapping[
    tuple[CredentialProvider, CredentialKind], Callable[[str], datetime | None]
] = MappingProxyType(
    {(CredentialProvider.META, CredentialKind.OAUTH_SUBSCRIPTION): muse_login_expiry}
)


class CredentialMaterial(BaseModel):
    """A credential, resolved into what a child process should see.

    `unset` is not decoration. Harbor's agents read the *ambient* environment,
    so leaving an inherited `ANTHROPIC_API_KEY` in place while setting an OAuth
    token produces a run billed to the wrong credential and recorded under the
    wrong tier.
    """

    env: dict[str, str] = Field(default_factory=dict)
    unset: frozenset[str] = Field(default_factory=frozenset)
    source: CredentialSource = CredentialSource.UNKNOWN

    def __repr__(self) -> str:
        """Variable names, never values.

        This is the one object that carries plaintext across module boundaries
        -- it lives on `JobSpec`, which sits in the launch path's locals across
        an `await` guarded by `logger.exception`. stdlib logging does not print
        frame locals, so nothing leaks from that today; rich, Sentry, and
        `pytest --tb=long` all do. Overriding the repr means the leak does not
        depend on which traceback formatter happens to be installed.
        """
        names = ", ".join(sorted(self.env))
        return f"CredentialMaterial(source={self.source.value}, env=[{names}])"

    __str__ = __repr__

    def apply(self, env: dict[str, str]) -> dict[str, str]:
        """Compose onto *env*: set ours, then remove what must be absent.

        Order is the whole content of this method. Removal runs last so a
        variable this credential explicitly sets is never removed by its own
        `unset` list, and so anything inherited from the parent process or from
        an earlier layer (a platform LiteLLM key) loses to the credential the
        run was actually launched with.
        """
        composed = dict(env)
        composed.update(self.env)
        for name in self.unset:
            composed.pop(name, None)
        return composed


#: Every variable any mapping below touches, set or unset.
#:
#: Exported so the runner and tests can assert on the *whole* reviewed surface.
#: The Harbor process ambient environment is already a positive allowlist; this
#: set does not strip it. Instead, each selected role carries the applicable
#: names from ``CredentialMaterial.unset`` so the supervisor can delete hostile
#: contributor literals before applying that role's values. Force flags stay on
#: the surface, but no mapping emits their dangerous one-byte values.
PROVIDER_ENV_SURFACE: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_FORCE_OAUTH",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "OPENROUTER_API_KEY",
        "OPENROUTER_BASE_URL",
        "CODEX_AUTH_JSON",
        "CODEX_AUTH_JSON_B64",
        "CODEX_ACCESS_TOKEN",
        "CODEX_FORCE_AUTH_JSON",
        # Harbor's codex agent resolves this FIRST, ahead of the blob we set
        # (codex.py:1308). An inherited value therefore points the run at
        # somebody else's auth.json while we still record the submitter's tier
        # -- so it is on the surface and in every OpenAI `unset` list below,
        # and the runner is the only thing allowed to set it.
        "CODEX_AUTH_JSON_PATH",
        # Codex honors this process variable when locating its login cache. A
        # contributor-controlled value can redirect either the Harbor agent or
        # RewardKit judge away from the cache selected for this job.
        "CODEX_HOME",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        # The Antigravity CLI's headless-auth surface
        # (`antigravity_cli.py:183-214`). `AGY_AUTH_JSON` is ours -- the blob
        # the vault carries, mirroring `CODEX_AUTH_JSON`. The other two are
        # Harbor's own and are deletion-only here: `_resolve_auth_token_path`
        # reads `AGY_AUTH_JSON_PATH` *first*, and `AGY_FORCE_AUTH_JSON` makes
        # it fall back to the operator's own `~/.gemini/antigravity-cli/`
        # token. Either one inherited from a shell silently runs somebody
        # else's job on the operator's Antigravity subscription while we still
        # record the submitter's tier. Only the runner may set the path.
        "AGY_AUTH_JSON",
        "AGY_AUTH_JSON_PATH",
        "AGY_FORCE_AUTH_JSON",
        # grok-build's session file: our blob, and Harbor's path it reads first.
        "GROK_AUTH_JSON",
        "GROK_AUTH_JSON_PATH",
        "XAI_API_KEY",
        # cursor-cli: the key Harbor already forwards, and the login file it
        # seeds from CURSOR_AUTH_JSON_PATH (harbor-patches cursor auth file).
        "CURSOR_API_KEY",
        "CURSOR_AUTH_JSON",
        "CURSOR_AUTH_JSON_PATH",
        # muse-code: the key run() reads, and the base URL run() would otherwise
        # inherit from a shell (native-only, so it is unset, never set).
        "META_API_KEY",
        "MUSE_CODE_BASE_URL",
        # Its sign-in: our blob, and the path Harbor seeds auth.json from with no key.
        "MUSE_AUTH_JSON",
        "MUSE_AUTH_JSON_PATH",
    }
)

#: Credential-bearing values that may be set through an explicit role channel.
#: The wider surface above also contains deletion-only process-control names;
#: accepting those as values would undo the fail-closed mappings in ``env_for``.
PROVIDER_CREDENTIAL_ENV_NAMES: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "CODEX_AUTH_JSON",
        "CODEX_AUTH_JSON_B64",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "AGY_AUTH_JSON",
        "GROK_AUTH_JSON",
        "CURSOR_API_KEY",
        "CURSOR_AUTH_JSON",
        "META_API_KEY",
        "MUSE_AUTH_JSON",
    }
)


def env_for(
    provider: CredentialProvider, kind: CredentialKind, secret: str
) -> CredentialMaterial:
    """What a run using this credential must see in its environment.

    One function, five branches, every branch citing the Harbor declaration it
    was read from. The temptation this resists is a `dict[provider, str]` of
    variable names: the mappings are not symmetric -- OAuth for Anthropic is
    one variable plus a flag, OAuth for OpenAI is a JSON document in three
    encodings -- and flattening them into a table would mean inventing the
    parts that do not fit.
    """
    source = credential_source_for(kind)

    match (provider, kind):
        case (CredentialProvider.ANTHROPIC, CredentialKind.OAUTH_SUBSCRIPTION):
            # claude_code.py:1607-1633 uses the OAuth token when its model
            # connection has no API key. The runner provides that condition by
            # removing both Anthropic key names. Do not emit FORCE_OAUTH=1:
            # Harbor scrubs the short AUTH value from every result artifact.
            return CredentialMaterial(
                env={"CLAUDE_CODE_OAUTH_TOKEN": secret},
                unset=frozenset(
                    {
                        "ANTHROPIC_API_KEY",
                        "ANTHROPIC_AUTH_TOKEN",
                        "CLAUDE_FORCE_OAUTH",
                    }
                ),
                source=source,
            )

        case (CredentialProvider.ANTHROPIC, CredentialKind.API_KEY):
            # claude_code.py:49 -- api_key_envs. The flag is unset explicitly:
            # a truthy CLAUDE_FORCE_OAUTH inherited from the parent shell makes
            # Harbor raise for a missing OAuth token rather than use this key.
            return CredentialMaterial(
                env={"ANTHROPIC_API_KEY": secret},
                unset=frozenset({"CLAUDE_FORCE_OAUTH", "CLAUDE_CODE_OAUTH_TOKEN"}),
                source=source,
            )

        case (CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION):
            # The secret is a whole Codex `auth.json` (auth_mode "chatgpt"), so
            # it goes out in every encoding its two consumers read:
            #   * the agent side wants a *file* (codex.py:1301-1396), which the
            #     runner materialises from CODEX_AUTH_JSON and points
            #     CODEX_AUTH_JSON_PATH at;
            #   * the verifier side wants it inline -- apex `[verifier.env]`
            #     declares CODEX_AUTH_JSON, CODEX_AUTH_JSON_B64, and
            #     CODEX_ACCESS_TOKEN, and rewardkit's codex judge reads them.
            #: **`CODEX_ACCESS_TOKEN` is deliberately NOT set, and setting it
            #: breaks the judge.** rewardkit branches on its presence
            #: (`rewardkit/agents.py:218-225`):
            #:
            #:     if access_token and (not api_key or force_oauth()):
            #:         flag = "--with-access-token"
            #:     elif api_key: ...
            #:     else: return          # uses the seeded auth.json cache
            #:
            #: `codex login --with-access-token` is Business/Enterprise only;
            #: a ChatGPT Plus/Pro subscription rejects it. And because this
            #: same mapping unsets `OPENAI_API_KEY`, setting the access token
            #: *guarantees* the first branch -- the two halves combine to make
            #: the failure certain rather than merely possible.
            #:
            #: Unset, rewardkit returns early and uses the login cache the task
            #: harness seeds from `CODEX_AUTH_JSON`, which is the documented
            #: subscription path and the one that works. Verified three ways
            #: sharing no code: a run without it scored oracle 1.0 across 8
            #: criteria, a run with it died on `codex login` exit 1, and the
            #: branch above says why. All 480 apex tasks declare
            #: `CODEX_AUTH_JSON` alongside it, so nothing needs it alone.
            #:
            #: It stays on `PROVIDER_ENV_SURFACE` and in the `unset` list
            #: below: the hazard is the variable being *set*, including by
            #: inheritance from the operator's shell.
            env = {
                "CODEX_AUTH_JSON": secret,
                "CODEX_AUTH_JSON_B64": base64.b64encode(secret.encode()).decode(),
            }
            return CredentialMaterial(
                env=env,
                # `CODEX_AUTH_JSON_PATH` is removed even though we are about to
                # set it: the runner writes the file and sets the path, and an
                # inherited value would otherwise win and silently run this job
                # on the operator's own subscription.
                unset=frozenset(
                    {
                        "OPENAI_API_KEY",
                        "CODEX_FORCE_AUTH_JSON",
                        "CODEX_AUTH_JSON_PATH",
                        "CODEX_HOME",
                        "CODEX_ACCESS_TOKEN",
                    }
                ),
                source=source,
            )

        case (CredentialProvider.OPENAI, CredentialKind.API_KEY):
            return CredentialMaterial(
                env={"OPENAI_API_KEY": secret},
                unset=frozenset(
                    {
                        "CODEX_FORCE_AUTH_JSON",
                        "CODEX_AUTH_JSON",
                        "CODEX_AUTH_JSON_B64",
                        "CODEX_ACCESS_TOKEN",
                        "CODEX_AUTH_JSON_PATH",
                        "CODEX_HOME",
                    }
                ),
                source=source,
            )

        case (CredentialProvider.GOOGLE, CredentialKind.API_KEY):
            # Both names, because the SDK generation split them and the apex
            # verifier env declares both. Setting one is a coin flip.
            return CredentialMaterial(
                env={"GOOGLE_API_KEY": secret, "GEMINI_API_KEY": secret},
                source=source,
            )

        case (CredentialProvider.ANTIGRAVITY, CredentialKind.OAUTH_SUBSCRIPTION):
            # `agy` has no API-key and no service-account path at all -- only
            # an OAuth token file, minted once by an interactive browser
            # sign-in and refreshed headlessly thereafter
            # (`antigravity_cli.py:216-231`). Harbor's adapter takes it as a
            # *path* on the host, so this follows the shape
            # `(OPENAI, OAUTH_SUBSCRIPTION)` already established: the blob
            # travels as `AGY_AUTH_JSON`, and `local_runner` writes the 0600
            # file and sets `AGY_AUTH_JSON_PATH`.
            #
            # The `unset` list is where the interesting part is. Two of the
            # names are Harbor's own resolution controls and are removed for
            # the same reason `CODEX_AUTH_JSON_PATH` is: `AGY_AUTH_JSON_PATH`
            # is read before anything we set, and `AGY_FORCE_AUTH_JSON` points
            # the run at the *operator's* token, so either one inherited from
            # a shell runs a contributor's job on somebody else's
            # subscription. The two Gemini key names go with them because the
            # adapter's `run()` forwards `GEMINI_API_KEY`/`GOOGLE_API_KEY`
            # from the host `os.environ` into the container verbatim
            # (`antigravity_cli.py:784-794`); they do not authenticate `agy`,
            # which is exactly what makes an inherited one dangerous -- it
            # would bill a third party's key with nothing in this run's
            # provenance pointing at it.
            return CredentialMaterial(
                env={"AGY_AUTH_JSON": secret},
                unset=frozenset(
                    {
                        "AGY_AUTH_JSON_PATH",
                        "AGY_FORCE_AUTH_JSON",
                        "GOOGLE_API_KEY",
                        "GEMINI_API_KEY",
                    }
                ),
                source=source,
            )

        case (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION):
            # grok-build reads a `grok login` session file (harbor-patches #39); the
            # trial's copy has no refresh token, and an unparseable file raises.
            return CredentialMaterial(
                env={"GROK_AUTH_JSON": grok_trial_session(secret)},
                unset=frozenset({"GROK_AUTH_JSON_PATH", "XAI_API_KEY"}),
                source=source,
            )

        case (CredentialProvider.CURSOR, CredentialKind.API_KEY):
            # cursor_cli.py run() copies CURSOR_API_KEY and does not read a login file.
            return CredentialMaterial(
                env={"CURSOR_API_KEY": secret},
                unset=frozenset({"CURSOR_AUTH_JSON", "CURSOR_AUTH_JSON_PATH"}),
                source=source,
            )

        case (CredentialProvider.CURSOR, CredentialKind.OAUTH_SUBSCRIPTION):
            # The runner writes the blob and sets the path; Harbor seeds
            # ~/.config/cursor/auth.json and must not also see the API key.
            return CredentialMaterial(
                env={"CURSOR_AUTH_JSON": secret},
                unset=frozenset({"CURSOR_API_KEY", "CURSOR_AUTH_JSON_PATH"}),
                source=source,
            )

        case (CredentialProvider.META, CredentialKind.API_KEY):
            # muse_code.py run() reads META_API_KEY, which wins over a sign-in. Its
            # base URL is native-only for now, so an inherited override is removed.
            return CredentialMaterial(
                env={"META_API_KEY": secret},
                unset=frozenset(
                    {"MUSE_CODE_BASE_URL", "MUSE_AUTH_JSON", "MUSE_AUTH_JSON_PATH"}
                ),
                source=source,
            )

        case (CredentialProvider.META, CredentialKind.OAUTH_SUBSCRIPTION):
            # The runner writes the blob and sets the path; with no key, Harbor seeds
            # the run's muse/auth.json from it and sets MUSE_AUTH_PATH.
            return CredentialMaterial(
                env={"MUSE_AUTH_JSON": secret},
                unset=frozenset(
                    {"META_API_KEY", "MUSE_AUTH_JSON_PATH", "MUSE_CODE_BASE_URL"}
                ),
                source=source,
            )

        case (CredentialProvider.OPENROUTER, CredentialKind.API_KEY):
            # Harbor 0.21's reviewed provider declaration accepts exactly this
            # key. OpenAI-compatible transport does not make this an OpenAI
            # credential, and inherited OpenAI authority must not win.
            return CredentialMaterial(
                env={"OPENROUTER_API_KEY": secret},
                unset=frozenset(
                    {"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE"}
                ),
                source=source,
            )

        case (candidate, CredentialKind.API_KEY) if _gateway_only(candidate):
            # Every LITELLM_BYOK row's key feeds the LiteLLM control plane only
            # (460): refusing materialization keeps it away from Harbor.
            raise CredentialNotMaterialisable(provider, kind)

        case (candidate, _) if _compute_kinds(candidate):
            # A compute credential starts machines; no agent or judge ever reads it.
            raise CredentialNotMaterialisable(provider, kind)

        case _:
            raise CredentialNotMaterialisable(provider, kind)


def agent_secret(
    run: PluginRun, provider: CredentialProvider, kind: CredentialKind, secret: str
) -> str:
    """What a plugin run's CLI is handed of this credential, as a trial gets it:
    `env_for`'s value for its sign-in variable, its harness's file or its API key."""
    files = {file.harness: file.blob_env for file in AGENT_CREDENTIAL_FILES}
    env = env_for(provider, kind, secret).env
    for name in (run.signin_env, files.get(run.harbor_agent or ""), run.api_key_env):
        if name is not None and name in env:
            return env[name]
    # Review (PR 1235), shown unreachable from a launch: `_check_route` saves only
    # pairs whose env_for keys the row reads (checked for every plugin row), and a
    # queued run keeps that saved credential, so no launch meets an unmapped pair.
    raise CredentialNotMaterialisable(provider, kind)
