"""Shared setup for tests of per-PR attestation files."""

import subprocess
from pathlib import Path

from typer.testing import CliRunner

from ge_okf.graph import build_knowledge_graph

runner = CliRunner()
NOTE = "okf/architectures/service.md"

PASS = """- note: okf/architectures/service.md
  by: claude/a
  at: "2026-10-12T10:00:00Z"
  kind: reread
  status: pass
  method: "Read the passage against service.py."
"""
RETRACTABLE = """- note: "okf/architectures/service.md"
  by: "codex/a"
  at: "2026-10-12T10:00:00Z"
  kind: reread
  status: pass
  method: "Read the service note."
"""
DEPENDENCY = """- note: okf/architectures/service.md
  by: claude/b
  at: "2026-10-12T11:00:00Z"
  kind: dependency-only
  status: unknown
  method: "Dependency-only: searched for upload, not read."
"""


def _bundle(root: Path, front: str = "") -> Path:
    """A one-note bundle under *root*/okf; returns the okf folder."""
    note = root / NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(
        "---\ntype: architecture\ntitle: Service\ndescription: Governs the service.\n"
        f"status: stable\n{front}---\n# Service\n",
        encoding="utf-8",
    )
    return root / "okf"


def _attest(okf: Path, text: str, name: str = "2026-10-12-pr.yaml") -> Path:
    """Write an attestation file into the bundle."""
    path = okf / "attestations" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _tier(okf: Path) -> str:
    """The graph's trust tier for the bundle's note."""
    graph = build_knowledge_graph(okf, workspace_root=okf.parent)
    node = next(node for node in graph.nodes if node.id == NOTE)
    return str(getattr(node.trust_tier, "value", node.trust_tier))


def _commit(root: Path) -> str:
    """Commit everything and return the commit."""
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e.invalid",
            "commit",
            "-qm",
            "c",
        ],
        cwd=root,
        check=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
