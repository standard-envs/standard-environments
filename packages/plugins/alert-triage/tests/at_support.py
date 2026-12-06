"""What the alert-triage tests share: the plugin's paths, the recorded data, and a served world's TLS and names."""

import importlib
import socket
import sys
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType

import pytest

HERE = Path(__file__).parent
PLUGIN = HERE.parent
GRAPH = PLUGIN / "src" / "graph"
DATA = HERE / "data"
REPO_ROOT = PLUGIN.parents[2]


APPS = PLUGIN / "evals" / "apps"


def app_module(name: str) -> ModuleType:
    """One of the fake apps, imported from the one apps folder."""
    if str(APPS) not in sys.path:
        sys.path.insert(0, str(APPS))
    module = importlib.import_module(name)
    assert Path(module.__file__ or "").parent == APPS, f"{name} came from {module.__file__}, not the apps folder"
    return module


def plugin_root() -> Path:
    """The folder of plugins the repo ships."""
    return PLUGIN.parent


#: The apps' own authority and leaf maker, which every TLS test uses.
certificate = app_module("authority").certificate


def send_to_loopback(monkeypatch: pytest.MonkeyPatch, names: Iterable[str], port: int) -> None:
    """Make this process look `names` up, on any port, as the server on loopback `port`; other names as usual."""
    faked, real = frozenset(names), socket.getaddrinfo
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)  # a proxy would look the faked names up itself

    def resolve(host, wanted, *rest, **named):
        """A faked name is the server; any other name is looked up as it would be."""
        return real("127.0.0.1", port, *rest, **named) if host in faked else real(host, wanted, *rest, **named)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
