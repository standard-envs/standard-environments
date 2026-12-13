"""Harbor agent entry point for GE's bundled sequential strategy."""

from pathlib import Path
from typing import Any

from multi_agent_harness.harbor.agent import TeamAgent

from ge_core.harbor.team_environment import ROLE_RELAY_STRATEGY


class RoleRelayTeamAgent(TeamAgent):
    """Bind the team agent to the strategy shipped in this GE package."""

    def __init__(self, *args: Any, orchestration: str, **kwargs: Any) -> None:
        """Load the installed role relay and report its public name."""
        if orchestration != ROLE_RELAY_STRATEGY:
            raise ValueError("the GE role relay requires orchestration='role-relay'")
        strategy = Path(__file__).with_name("role_relay.py")
        super().__init__(*args, orchestration=str(strategy), **kwargs)
        self.orchestration_name = ROLE_RELAY_STRATEGY
