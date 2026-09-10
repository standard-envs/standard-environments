from contextvars import ContextVar
from types import SimpleNamespace

from harbor.environments.base import BaseEnvironment


class ScopedEnvironment(SimpleNamespace):
    """Use Harbor's real environment overlays without provisioning a container."""

    scoped_exec_env = BaseEnvironment.scoped_exec_env
    _merge_env = BaseEnvironment._merge_env

    def __init__(self, *, persistent_env=None, **kwargs):
        super().__init__(**kwargs)
        self._persistent_env = dict(persistent_env or {})
        self._exec_env_overlays = ContextVar("direct_port_exec_env", default=())
