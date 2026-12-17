"""Direct contracts for shared polling inventory inputs."""

from collections import Counter
from pathlib import Path

import pytest

import scripts.polling_guard.common as common
from scripts.polling_guard.common import (
    CONFIG_NAMES,
    Site,
    closing,
    config_enabled,
    runtime_source,
)


def test_site_identity_count_and_order() -> None:
    """Sites count by path, owner and kind and sort deterministically."""
    first = Site("scripts/a.py", "run", "wait")
    counts = Counter(
        [
            first,
            Site("scripts/a.py", "run", "wait"),
            Site("scripts/a.py", "run", "timer"),
        ]
    )
    assert counts[first] == 2
    assert len(counts) == 2
    assert sorted(
        [Site("web/b.ts", "f", "wait"), first, Site("scripts/a.py", "a", "wait")]
    ) == [
        Site("scripts/a.py", "a", "wait"),
        first,
        Site("web/b.ts", "f", "wait"),
    ]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("services/api/main.py", True),
        ("packages/ge-core/src/ge_core/service.py", True),
        ("cli/src/ge_cli/main.py", True),
        ("cli/example/demo/environment/server.py", True),
        (".github/workflows/deploy.yml", True),
        (".githooks/pre-push", True),
        ("landing/src/page.astro", True),
        ("ramp-up/setup.sh", True),
        ("catalog/mcp/server.py", False),
        ("web/src/app.tsx", True),
        ("infra/temporal/config.yaml", True),
        ("infra/zero/test_sqlite_scratch.sh", True),
        ("mise.toml", True),
        ("Makefile", True),
        ("scripts/.env.local", True),
        ("images/worker.Dockerfile", True),
        ("services/api/tests/test_app.py", False),
        ("web/src/__tests__/app.ts", False),
        ("scripts/fixtures/input.py", False),
        ("cli/evals/example.py", False),
        ("web/node_modules/pkg/index.js", False),
        ("web/src/app.spec.tsx", False),
        ("docs/app.py", False),
        ("services/api/readme.md", False),
    ],
)
def test_runtime_input_paths(path: str, expected: bool, tmp_path: Path) -> None:
    """Admit runtime roots and config types while excluding test inputs."""
    assert runtime_source(path, root=tmp_path) is expected


def test_extensionless_shell_shebangs(tmp_path: Path) -> None:
    """Existing extensionless files need a shell shebang except hooks."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "shell").write_text("#!/usr/bin/env -S bash -e\necho ok\n")
    (scripts / "python").write_text("#!/usr/bin/env python3\npass\n")
    (scripts / "plain").write_text("echo ok\n")
    assert runtime_source("scripts/shell", root=tmp_path)
    assert not runtime_source("scripts/python", root=tmp_path)
    assert not runtime_source("scripts/plain", root=tmp_path)
    assert runtime_source("scripts/missing", root=tmp_path)
    assert runtime_source(".githooks/pre-push", root=tmp_path)


def test_config_literal_rules() -> None:
    """Only explicit watchfiles disable strings turn a setting off."""
    assert set(CONFIG_NAMES) == {
        "WATCHFILES_FORCE_POLLING",
        "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS",
        "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS",
        "pollInterval",
    }
    for value in ("false", "DISABLE", "Disabled"):
        assert not config_enabled("WATCHFILES_FORCE_POLLING", value)
    for value in ("", "0", "true"):
        assert config_enabled("WATCHFILES_FORCE_POLLING", value)
    for name in CONFIG_NAMES[1:]:
        assert config_enabled(name, "0")
    assert "refetchInterval" in common.JAVASCRIPT_LITERAL_KEYS
    assert "refetchInterval" not in CONFIG_NAMES
    assert set(CONFIG_NAMES) <= set(common.JAVASCRIPT_LITERAL_KEYS)


def test_closing_balances_already_masked_delimiters() -> None:
    """Find the outer close and return the end when it is missing."""
    source = "call((x),     [y]) trailing"
    assert closing(source, source.index("("), "(", ")") == source.index(") trailing")
    assert closing("call((x)", 4, "(", ")") == len("call((x)")
