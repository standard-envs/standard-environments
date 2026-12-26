"""Provider identifiers and credential environment names."""

from enum import StrEnum


class CredentialProvider(StrEnum):
    """Provider identifiers registered for a platform credential."""

    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    GOOGLE = "google"
    OPENROUTER = "openrouter"
    CHEAPERINFERENCE = "cheaperinference"
    #: An OpenAI-compatible key, gateway-routed like CheaperInference (460);
    #: a new member also needs its `ALTER TYPE credential_provider` migration.
    DEEPSEEK = "deepseek"
    #: Gradiated's OpenAI-compatible inference API, gateway-routed like DeepSeek.
    GRADIATED = "gradiated"
    #: Antigravity OAuth is a distinct consent and auth channel from Gemini.
    #: Existing Google subscription rows keep their original meaning.
    ANTIGRAVITY = "antigravity"
    #: xAI's `grok` CLI signed in with `grok login`: a session file that grok-build
    #: reads from `~/.grok/auth.json`, refreshed by the platform alone.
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
    #: A service credential (`SERVICE_PROVIDERS`): it authenticates an external
    #: service and `env_for` never hands it to an agent, judge or job env.
    LINEAR = "linear"


class CredentialKind(StrEnum):
    """A subscription credential, provider API key or organization admin key."""

    #: An OAuth token or token bundle from a subscription the user already
    #: pays for. `claude setup-token` output; a Codex `auth.json`.
    OAUTH_SUBSCRIPTION = "oauth_subscription"
    #: The user's own provider API key, billed per token. Also what LiteLLM
    #: needs for the judge half of a run (R27).
    API_KEY = "api_key"
    API_PROXY = "api_proxy"
    #: An organization admin key: it reads the org's billing for Check usage and
    #: cannot call a model, so `env_for` has no path for it and no run uses it.
    #: Review: `credential_source_for` still says `byo_api_key` for it; every run
    #: path refuses it first, so no run reads that source.
    ADMIN_KEY = "admin_key"


GATEWAY_KINDS = frozenset({CredentialKind.API_KEY})


#: Variables the platform's credential mappings set or unset. Each role can
#: delete contributor literals before applying its reviewed environment.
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
        # Harbor reads this before our auth blob, so the runner clears
        # contributor values and is the only caller that may set it.
        "CODEX_AUTH_JSON_PATH",
        # Codex honors this process variable when locating its login cache. A
        # contributor-controlled value can redirect either the Harbor agent or
        # RewardKit judge away from the cache selected for this job.
        "CODEX_HOME",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        # Only AGY_AUTH_JSON carries the vault value. The other names
        # are cleared so they cannot override it in Harbor.
        "AGY_AUTH_JSON",
        "AGY_AUTH_JSON_PATH",
        "AGY_FORCE_AUTH_JSON",
        # grok-build's session file: our blob, and Harbor's path it reads first.
        "GROK_AUTH_JSON",
        "GROK_AUTH_JSON_PATH",
        "XAI_API_KEY",
        # cursor-cli: the key Harbor already forwards, and the login file it
        # seeds from CURSOR_AUTH_JSON_PATH.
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
#: Process controls are deletion-only and cannot be set through that channel.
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
