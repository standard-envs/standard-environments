"""The step's settings: the target, the reader account, and where Slack is told."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / "config" / "settings.toml"
#: The agent's folder: the policy, skills and target rows the sandboxed roles read.
GRAPH = Path(__file__).resolve().parents[1] / "graph"


@dataclass(frozen=True)
class Settings:
    """What `src/config/settings.toml` says."""

    target: str
    reader_account: str
    slack_channel: str
    run_url: str


def load_settings(path: Path = CONFIG) -> Settings:
    """Read the settings file."""
    raw = tomllib.loads(path.read_text())
    return Settings(raw["target"], raw["reader_account"], raw["slack"]["channel"], raw["slack"]["run_url"])
