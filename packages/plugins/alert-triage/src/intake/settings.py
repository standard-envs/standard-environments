"""The plugin's settings: the target, the reader account, and where Slack is told; the intake
reads them in the worker, so they live with it, and the step imports them from here."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / "config" / "settings.toml"


@dataclass(frozen=True)
class Settings:
    """What `src/config/settings.toml` says."""

    target: str
    reader_account: str
    slack_channel: str
    run_url: str
    sign_in_url: str
    #: The Gmail search whose senders Settings offers as new sources.
    suggest_query: str


def load_settings(path: Path = CONFIG) -> Settings:
    """Read the settings file."""
    raw = tomllib.loads(path.read_text())
    slack = raw["slack"]
    return Settings(
        raw["target"],
        raw["reader_account"],
        slack["channel"],
        slack["run_url"],
        raw["gmail"]["sign_in_url"],
        raw["gmail"]["suggest_query"],
    )
