"""Target profiles: what is specific to one repository, as a data row."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PrSection:
    """One heading of the pull request body and what fills it, in order."""

    title: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Target:
    """One repository the bot opens pull requests on."""

    repo: str
    remote: str
    default_branch: str
    branch_prefix: str
    runbook: str
    commit_name: str
    commit_email: str
    pr_sections: tuple[PrSection, ...]
    pre_push_hook: str
    log_record_start: str
    protected_paths: tuple[str, ...]


def load_target(path: Path) -> Target:
    """Read one targets/*.toml row."""
    row = tomllib.loads(path.read_text())
    row["pr_sections"] = tuple(PrSection(section["title"], tuple(section["sources"])) for section in row["pr_sections"])
    row["protected_paths"] = tuple(row["protected_paths"])
    return Target(**row)


def branch_name(target: Target, source: str, ref: str) -> str:
    """Name the bot's branch for one alert."""
    return f"{target.branch_prefix}{source}-{re.sub(r'[^A-Za-z0-9._-]', '-', ref)}"
