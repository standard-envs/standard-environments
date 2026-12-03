"""What the alert-triage tests share: the plugin's paths, the recorded data, and a served world's TLS and names."""

import importlib
import importlib.util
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


WORLD = PLUGIN / "evals" / "generator" / "world"


def world_module(name: str) -> ModuleType:
    """One of the eval's fakes, imported as its sidecar does, from the one world folder."""
    if str(WORLD) not in sys.path:
        sys.path.insert(0, str(WORLD))
    module = importlib.import_module(name)
    assert Path(module.__file__ or "").parent == WORLD, f"{name} came from {module.__file__}, not the eval's world"
    return module


def generator() -> ModuleType:
    """The eval's generator, imported from its own folder as `python generate.py` runs it."""
    folder = WORLD.parent
    if str(folder) not in sys.path:
        sys.path.append(str(folder))  # last, so its `world/` and `replay/` folders never hide the modules inside them
    module = importlib.import_module("generate")
    assert Path(module.__file__ or "").parent == folder, f"generate came from {module.__file__}"
    return module


def oracle() -> ModuleType:
    """The eval's oracle, loaded from its file under a name no other `solve` module takes."""
    spec = importlib.util.spec_from_file_location("alert_triage_eval_oracle", WORLD.parent / "oracle" / "solve.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def plugin_root() -> Path:
    """The folder of plugins the repo ships."""
    return PLUGIN.parent


#: The world's own authority and leaf maker, as its sidecar runs it; the tests use the same one.
certificate = world_module("authority").certificate


def send_to_loopback(monkeypatch: pytest.MonkeyPatch, names: Iterable[str], port: int) -> None:
    """Make this process look `names` up, on any port, as the server on loopback `port`; other names as usual."""
    faked, real = frozenset(names), socket.getaddrinfo
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)  # a proxy would look the faked names up itself

    def resolve(host, wanted, *rest, **named):
        """A faked name is the server; any other name is looked up as it would be."""
        return real("127.0.0.1", port, *rest, **named) if host in faked else real(host, wanted, *rest, **named)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
