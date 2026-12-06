"""An image that installs the `mcp` package pins pydantic beside it."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MCP_INSTALL = re.compile(r"\bpip install\b[^\n]*\bmcp\b")
PYDANTIC_PIN = re.compile(r"\bpydantic==\d")


def _installs_mcp_unpinned(dockerfile_text: str) -> bool:
    """Whether the Dockerfile pip-installs `mcp` and never pins pydantic."""
    text = dockerfile_text.replace("\\\n", " ")
    return bool(MCP_INSTALL.search(text)) and not PYDANTIC_PIN.search(text)


def _mcp_dockerfiles() -> list[str]:
    """Tracked Dockerfiles, repo-relative, whose pip install line names `mcp`."""
    listed = subprocess.run(
        ["git", "ls-files", "*Dockerfile*"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    files = [name for name in listed if (ROOT / name).is_file()]
    return [
        name
        for name in files
        if MCP_INSTALL.search((ROOT / name).read_text().replace("\\\n", " "))
    ]


def test_every_image_that_installs_mcp_pins_pydantic() -> None:
    """Unpinned, `mcp` takes the newest pydantic, which broke demo-mcp's oracle."""
    installing = _mcp_dockerfiles()
    assert installing, "the scan found no Dockerfile that installs mcp"
    unpinned = [
        name for name in installing if _installs_mcp_unpinned((ROOT / name).read_text())
    ]
    assert unpinned == [], (
        f"these Dockerfiles install mcp without pydantic==: {unpinned}"
    )


def test_the_matcher_flags_an_mcp_install_with_no_pydantic_pin() -> None:
    """The check reads a pin on a continued line and refuses a bare `mcp==` install."""
    bare = (
        "RUN python3 -m venv /opt/mcp \\\n"
        "    && /opt/mcp/bin/pip install --no-cache-dir mcp==1.13.1\n"
    )
    pinned = bare.rstrip("\n") + " pydantic==2.13.5\n"
    assert _installs_mcp_unpinned(bare)
    assert not _installs_mcp_unpinned(pinned)
    assert not _installs_mcp_unpinned(
        "RUN pip install --no-cache-dir requests==2.32.3\n"
    )
