import json
import subprocess

from alert_triage.triage.locked import (
    locked_copies,
    npm_versions,
    pnpm_versions,
    uv_versions,
)
from at_support import REPO_ROOT

PNPM = """packages:

  '@babel/core@7.28.5':
    resolution: {integrity: sha512-abc}

  undici@7.30.1:
    resolution: {integrity: sha512-def}

  undici@8.12.3:
    resolution: {integrity: sha512-ghi}

  undici-types@7.16.0:
    resolution: {integrity: sha512-jkl}

snapshots:

  undici@7.30.1: {}
"""
NPM = json.dumps(
    {
        "packages": {
            "": {"name": "zero"},
            "node_modules/undici": {"version": "7.30.1"},
            "node_modules/jsdom/node_modules/undici": {"version": "8.12.3"},
            "node_modules/undici-types": {"version": "7.16.0"},
        }
    }
)
UV = """version = 1

[[package]]
name = "pyjwt"
version = "2.14.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "ge-core"
source = { editable = "packages/ge-core" }
"""


def test_pnpm_reads_each_version_of_the_package_only():
    """Pnpm reads each version of the package only."""
    assert pnpm_versions(PNPM, "undici") == {"7.30.1", "8.12.3"}


def test_pnpm_reads_a_quoted_scoped_package():
    """Pnpm reads a quoted scoped package."""
    assert pnpm_versions(PNPM, "@babel/core") == {"7.28.5"}


def test_npm_reads_nested_copies_and_not_a_longer_name():
    """Npm reads nested copies and not a longer name."""
    assert npm_versions(NPM, "undici") == {"7.30.1", "8.12.3"}


def test_uv_compares_names_the_way_pypi_does():
    """Uv compares names the way pypi does."""
    assert uv_versions(UV, "PyJWT") == {"2.14.0"}


def test_a_package_with_no_version_is_left_out():
    """A package with no version is left out."""
    assert uv_versions(UV, "ge-core") == set()


def test_a_lockfile_with_a_longer_name_is_read(run_dir):
    # GE's runbook lists generator-package-lock.json, the skill2env creator image's npm lock.
    """A lockfile with a longer name is read."""
    lock = run_dir / "generator-package-lock.json"
    lock.write_text(json.dumps({"packages": {"node_modules/undici": {"version": "7.30.0"}}}))
    subprocess.run(["git", "-C", str(run_dir), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(run_dir), "add", "-A"], check=True)
    copies = locked_copies(run_dir, "undici")
    assert [(c.path, c.version, c.ecosystem) for c in copies] == [(lock.name, "7.30.0", "npm")]


def test_it_reads_this_repositorys_own_lock():
    """It reads this repositorys own lock."""
    copies = locked_copies(REPO_ROOT, "deepagents")
    assert [(c.path, c.version, c.ecosystem) for c in copies] == [("uv.lock", "0.7.30", "PyPI")]
