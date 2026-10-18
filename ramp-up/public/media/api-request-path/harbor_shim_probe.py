"""THROWAWAY probe: lets the real ge_api code import where the private `harbor`
fork is missing, by serving placeholder classes for any missing
harbor*/rewardkit* module. Nothing in the workspace is edited. Everything else is
the real code."""

import importlib.abc
import importlib.machinery
import os
import signal
import sys
import types


class _Mod(types.ModuleType):
    """Placeholder module that invents an empty class for any attribute asked."""

    __path__ = []

    def __getattr__(self, name):
        """Return (and cache) a placeholder class named after the attribute."""
        if name.startswith("__"):
            raise AttributeError(name)
        cls = type(name, (), {"__module__": self.__name__})
        setattr(self, name, cls)
        return cls


class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Meta-path finder serving placeholder modules for harbor and rewardkit."""

    def find_spec(self, fullname, path, target=None):
        """Return a package spec for harbor*/rewardkit* module names only."""
        root = fullname.split(".")[0]
        if root in ("harbor", "rewardkit"):
            return importlib.machinery.ModuleSpec(fullname, self, is_package=True)

    def create_module(self, spec):
        """Create the placeholder module for a spec."""
        return _Mod(spec.name)

    def exec_module(self, module):
        """Execute nothing; placeholder modules have no body."""
        pass


# Put first so the empty `harbor` namespace dir in site-packages is ignored.
sys.meta_path.insert(0, _Finder())

# Windows-only gaps (POSIX modules the repo imports at load time).

for _n, _v in (("SIGHUP", 1), ("SIGKILL", 9), ("SIGQUIT", 3)):
    if not hasattr(signal, _n):
        setattr(signal, _n, _v)
for _m in ("pwd", "grp"):
    if _m not in sys.modules:
        try:
            __import__(_m)
        except ImportError:
            sys.modules[_m] = _Mod(_m)

for _n in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC"):
    if not hasattr(os, _n):
        setattr(os, _n, 0)

# fcntl/termios placeholders: no-op locks, and an ioctl that fails the way a
# non-tty does (alembic and pytest catch OSError there).
if "fcntl" not in sys.modules:
    try:
        import fcntl  # noqa: F401
    except ImportError:
        _f = types.ModuleType("fcntl")
        _f.LOCK_SH, _f.LOCK_EX, _f.LOCK_NB, _f.LOCK_UN = 1, 2, 4, 8
        _f.flock = lambda *a, **k: None
        _f.lockf = lambda *a, **k: None

        def _ioctl(*a, **k):
            """Fail like ioctl on a non-tty."""
            raise OSError("no tty on Windows")

        _f.ioctl = _ioctl
        sys.modules["fcntl"] = _f
        _t = types.ModuleType("termios")
        _t.TIOCGWINSZ = 0x5413
        sys.modules["termios"] = _t

# Windows lacks pthread_sigmask; the repo's root conftest only saves/restores it.
if not hasattr(signal, "pthread_sigmask"):
    signal.SIG_BLOCK = 0
    signal.SIG_SETMASK = 2
    signal.pthread_sigmask = lambda how, mask: set()
