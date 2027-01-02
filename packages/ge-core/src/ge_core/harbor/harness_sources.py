"""Original project repositories, distinct from Harbor's installation adapters."""

# None means the original implementation has no maintained source location here.
ORIGINAL_REPOSITORIES: dict[str, str | None] = {
    "pi": "earendil-works/pi",
    "eve": "vercel/eve",
    "fabric": "NVIDIA/NeMo-Fabric",
    "opencode": "anomalyco/opencode",
    "opencode-v2": "anomalyco/opencode",
    "kiro-cli": None,
    "deepseek-harness": "deepseek-ai/deepseek-harness",
    "zcode": "zai-org/ZCode",
    "copilot-sdk": "microsoft/copilot-sdk",
    "kimi-code": "MoonshotAI/kimi-code",
    "kimi-cli": "MoonshotAI/kimi-cli",
    "nemo-agent": "NVIDIA/NeMo-Agent-Toolkit",
    "codex": "openai/codex",
    "goose": "aaif-goose/goose",
    "aider": "Aider-AI/aider",
    "cline-cli": "cline/cline",
    "gemini-cli": "google-gemini/gemini-cli",
    "mini-swe-agent": "SWE-agent/mini-swe-agent",
    "swe-agent": "SWE-agent/SWE-agent",
    "openhands": "OpenHands/OpenHands",
    "openhands-sdk": "OpenHands/software-agent-sdk",
    "trae-agent": "bytedance/trae-agent",
    "qwen-coder": "QwenLM/qwen-code",
    "openclaw": "openclaw/openclaw",
    "hermes": "NousResearch/hermes-agent",
    "deerflow": "bytedance/deer-flow",
    "dspy-rlm": "stanfordnlp/dspy",
    "langgraph": "langchain-ai/langgraph",
    "strands": "strands-agents/harness-sdk",
    "code-puppy": "mpfaffenberger/code_puppy",
    "vibe": "mistralai/mistral-vibe",
    "claude-code": None,
    "copilot-cli": None,
    "cursor-cli": None,
    "antigravity-cli": None,
    "antigravity-sdk": None,
    "devin": None,
    "junie": None,
    "acp": None,
    "cortex-code": None,
    "rovodev-cli": None,
    "grok-build": None,
    "mimo": None,
    "mcode": None,
    "fx": None,
    "fx-dev": None,
    "muse-code": None,
}


HARBOR_IMPLEMENTATIONS = frozenset({"oracle", "nop", "terminus-2", "computer-1"})

SOURCE_NOTES = {
    "kiro-cli": "Kiro CLI distributes its own installer; browse the Harbor adapter.",
    "kimi-cli": (
        "Upstream MoonshotAI/kimi-cli is archived; keep this ID for history "
        "and use kimi-code for new runs."
    ),
    "nemo-agent": (
        "Upstream NVIDIA/NeMo-Agent-Toolkit is archived; keep this ID for history. "
        "Upstream points to NVIDIA/NeMo-Fabric for execution (check fabric "
        "Integration details for status) and NeMo-Relay for instrumentation."
    ),
    "acp": "ACP connects to your chosen harness. Its protocol adapter is available.",
    "mcode": "MiniMax Code source is not cataloged. Its Harbor adapter is available.",
    "fx": "fx source is not cataloged here. Its Harbor adapter is available.",
    "fx-dev": "fx source is not cataloged here. Its Harbor adapter is available.",
}


def source_description(name: str) -> str:
    """Describe source availability independently of model and execution admission."""
    if name in HARBOR_IMPLEMENTATIONS:
        return "Implementation included in Harbor. Browse and download its source."
    note = SOURCE_NOTES.get(name)
    if ORIGINAL_REPOSITORIES.get(name):
        base = (
            "Browse and download the original project, or inspect its Harbor adapter."
        )
        return f"{note} {base}" if note else base
    return (
        note
        or "Original source is not cataloged here. The Harbor adapter is available."
    )
