"""Native FM-Bench execution seam; not a launchable Harbor adapter.
The environment supplies the actual Game and RunRecorder; see fm_bench_README.md.
"""

from typing import Any

UPSTREAM_REVISION = "271323ba6b70f9295b4cbd30923c80b0202c71ce"
RECORDED_OPTIONS = (
    "spend_cap_usd",
    "ablations",
    "max_tokens",
    "soft_turn_limit",
    "hard_turn_limit",
    "memory_mode",
)


def play_task(
    game: Any,
    recorder: Any,
    *,
    api_key: str,
    base_url: str | None = None,
    packet: dict[str, Any] | None = None,
    adapter: Any = None,
) -> dict[str, Any]:
    """Play the supplied task state with its recorded native harness settings.

    Must run inside the pinned isolated FM-Bench interpreter. ``packet`` is the
    native replay cursor when resuming; its absence means the supplied game has
    not started. The task provider owns that distinction and recorder persistence.
    """
    config = recorder.manifest["config"]
    required = {"model", "seed", "years", "club", "param_overrides"}
    missing = (required | set(RECORDED_OPTIONS)) - config.keys()
    if missing:
        raise ValueError(f"FM-Bench recorder lacks frozen settings: {sorted(missing)}")
    if game.world.seed != config["seed"]:
        raise ValueError("FM-Bench game seed differs from recorded task seed")
    # RunRecorder replay is driven by engine actions; fabricating a resumed
    # packet or replaying game.start() would silently change benchmark state.
    if packet is None and recorder.manifest.get("stops_completed", 0):
        raise ValueError("Resuming a recorded FM-Bench task requires its live packet")
    if game.started != (packet is not None):
        raise ValueError("FM-Bench start/resume packet disagrees with task game state")

    from runner.llm_agent import LLMAgent

    agent = LLMAgent(
        model=config["model"],
        api_key=api_key,
        base_url=base_url,
        recorder=recorder,
        adapter=adapter,
        prior_spend_usd=recorder.manifest.get("cost", {}).get("cost_usd", 0.0),
        cap_mode=config.get("cap_mode", "settle"),
        **{key: config[key] for key in RECORDED_OPTIONS},
    )
    # Upstream owns decision stops, memory, draft recovery, committed actions,
    # spend-cap settlement/suspension and RunRecorder.finish().
    return agent.play(game, packet=packet)
