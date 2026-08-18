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
    harbor/agents/installed/claude_code.py:1588  CLAUDE_FORCE_OAUTH
    harbor/agents/installed/codex.py:1301        CODEX_AUTH_JSON_PATH / _FORCE_
    apex-agents/<task>/task.toml [verifier.env]  CODEX_AUTH_JSON_B64, ...

**Materialisation also says what to *unset*.** Setting `CLAUDE_CODE_OAUTH_TOKEN`
is not sufficient: Harbor's `claude_code` keeps `ANTHROPIC_API_KEY` by default
and only drops it when `CLAUDE_FORCE_OAUTH` is truthy, so a subscription run in
a shell that happens to export an API key would quietly bill the key instead of
the subscription -- and record the wrong `credential_source` for it. An
inherited variable is exactly as dangerous as a wrong one, which is why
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
from enum import StrEnum

from pydantic import BaseModel, Field

from ge_core.models.market import CredentialSource

__all__ = [
    "PROVIDER_ENV_SURFACE",
    "CredentialKind",
    "CredentialMaterial",
    "CredentialNotMaterialisable",
    "CredentialProvider",
    "credential_source_for",
    "env_for",
]


class CredentialProvider(StrEnum):
    """Whose credential this is.

    The three providers SPEC 5.3c's licensing table names. Deliberately *not*
    "every provider Harbor's agent roster can reach": an entry here is a claim
    that we know which env vars satisfy it and what its terms permit, and a
    provider we cannot say that about must not be offerable (102's `unknown`
    state).
    """

    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    GOOGLE = "google"


class CredentialKind(StrEnum):
    """Which of the two credential paths this is (R24, R27).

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


class CredentialNotMaterialisable(Exception):
    """No verified env-var mapping exists for this provider/kind pair.

    Raised at run time, never at registration time. The vault stores what a
    user asserts; this is the point where "we do not know how to use it" has to
    be said out loud instead of producing a run that fails in a container.
    """

    def __init__(self, provider: CredentialProvider, kind: CredentialKind) -> None:
        self.provider = provider
        self.kind = kind
        super().__init__(
            f"no verified credential mapping for {provider.value}/{kind.value}; "
            "its subscription terms are unresearched (SPEC 5.3c), so a run "
            "under it would be a guess about someone else's licence"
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
#: Exported so the runner and the tests can assert on the *whole* surface --
#: "no `ANTHROPIC_API_KEY` in the child env" is only a meaningful claim if the
#: set of variables credentials can reach is written down somewhere.
PROVIDER_ENV_SURFACE: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_FORCE_OAUTH",
        "OPENAI_API_KEY",
        "CODEX_AUTH_JSON",
        "CODEX_AUTH_JSON_B64",
        "CODEX_ACCESS_TOKEN",
        "CODEX_FORCE_AUTH_JSON",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
    }
)


def _codex_access_token(auth_json: str) -> str | None:
    """`tokens.access_token` out of a Codex `auth.json`, if it is one.

    Best-effort by design: the apex tasks accept `CODEX_ACCESS_TOKEN` as an
    alternative to the full blob, so supplying it when we can read it costs
    nothing, and a blob we cannot parse is still perfectly usable as
    `CODEX_AUTH_JSON`. Raising here would refuse a credential that works.
    """
    try:
        parsed = json.loads(auth_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    tokens = parsed.get("tokens")
    if not isinstance(tokens, dict):
        return None
    token = tokens.get("access_token")
    return token if isinstance(token, str) and token else None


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
            # claude_code.py:1588-1633 -- CLAUDE_FORCE_OAUTH drops the API key
            # so the CLI authenticates with the subscription token. Without the
            # flag the token is ignored and the API key bills instead.
            return CredentialMaterial(
                env={
                    "CLAUDE_CODE_OAUTH_TOKEN": secret,
                    "CLAUDE_FORCE_OAUTH": "1",
                },
                unset=frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}),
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
            env = {
                "CODEX_AUTH_JSON": secret,
                "CODEX_AUTH_JSON_B64": base64.b64encode(secret.encode()).decode(),
                "CODEX_FORCE_AUTH_JSON": "1",
            }
            access_token = _codex_access_token(secret)
            if access_token is not None:
                env["CODEX_ACCESS_TOKEN"] = access_token
            return CredentialMaterial(
                env=env, unset=frozenset({"OPENAI_API_KEY"}), source=source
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

        case _:
            raise CredentialNotMaterialisable(provider, kind)
