"""The Zero sources the web imports find web's packages through per-package links,
made by the Makefile and by the pre-push gate."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import run_touched_tests as gate

ROOT = Path(__file__).resolve().parents[2]


def _link(tree: Path) -> None:
    """Run the Makefile's link target in *tree*."""
    subprocess.run(["make", "services/zero/node_modules"], cwd=tree, check=True)


def _web_and_zero(tree: Path) -> None:
    """This repository's Makefile, installed web packages, and a Zero service needing
    two of them and one more."""
    shutil.copy2(ROOT / "Makefile", tree / "Makefile")
    (tree / "web").mkdir()
    for name in ("package.json", "pnpm-lock.yaml"):
        (tree / "web" / name).write_text("{}\n")
    for package in ("zod", "@rocicorp/zero"):
        (tree / "web/node_modules" / package).mkdir(parents=True)
        (tree / "web/node_modules" / package / "index.js").write_text("// web's\n")
    (tree / "services/zero").mkdir(parents=True)
    dependencies = {"@rocicorp/zero": "1", "postgres": "1", "zod": "1"}
    (tree / "services/zero/package.json").write_text(
        json.dumps({"dependencies": dependencies})
    )


@pytest.mark.parametrize(
    ("target", "check"),
    [
        ("lint-web", "pnpm type-check"),
        ("test-web", "pnpm test"),
        ("build-web", "pnpm build"),
    ],
)
def test_web_checks_link_the_zero_sources_to_web_packages(
    tmp_path: Path, target: str, check: str
) -> None:
    """Each package Zero's sources need that web has links to web's copy before a web
    check, as images/web/Dockerfile resolves them, and git ignores the links."""
    _web_and_zero(tmp_path)
    planned = subprocess.run(
        ["make", "-n", target], cwd=tmp_path, capture_output=True, text=True
    )
    assert planned.returncode == 0, planned.stderr
    assert 0 <= planned.stdout.find("ln -sfn") < planned.stdout.find(check)
    _link(tmp_path)
    linked = tmp_path / "services/zero/node_modules"
    assert not linked.is_symlink()
    for package in ("zod", "@rocicorp/zero"):
        assert (linked / package).is_symlink()
        assert (linked / package).resolve() == (
            tmp_path / "web/node_modules" / package
        ).resolve()
    assert not (linked / "postgres").exists()
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "--", "services/zero/node_modules/zod"], cwd=ROOT
    )
    assert ignored.returncode == 0


@pytest.mark.parametrize(
    ("locks", "manager"),
    [
        (("pnpm-lock.yaml",), "pnpm"),
        (("bun.lock",), "bun"),
        (("pnpm-lock.yaml", "bun.lock"), "pnpm"),
    ],
)
def test_a_fresh_checkout_installs_web_before_linking(
    tmp_path: Path, locks: tuple[str, ...], manager: str
) -> None:
    """The hook may link ahead of an older tree's own web lint, before anything is
    installed, so the link target installs web's packages first."""
    _web_and_zero(tmp_path)
    (tmp_path / "web/pnpm-lock.yaml").unlink()
    for lock in locks:
        (tmp_path / "web" / lock).touch()
    shutil.rmtree(tmp_path / "web/node_modules")
    planned = subprocess.run(
        ["make", "-n", "services/zero/node_modules"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert planned.returncode == 0, planned.stderr
    install = planned.stdout.find(f"cd web && {manager} install --frozen-lockfile")
    assert 0 <= install < planned.stdout.find("ln -sfn")


@pytest.mark.parametrize(
    ("locks", "run", "execute"),
    [
        (("pnpm-lock.yaml",), "pnpm", "pnpm exec"),
        (("bun.lock",), "bun run", "bun run"),
        (("pnpm-lock.yaml", "bun.lock"), "pnpm", "pnpm exec"),
    ],
)
@pytest.mark.parametrize(
    ("target", "scripts"),
    [
        ("test-web", ("test",)),
        ("coverage-web", ()),
        ("build-web", ("build",)),
        ("lint-web", ("type-check", "lint")),
        ("fmt", ("lint:fix",)),
    ],
)
def test_web_recipes_use_the_lock_selected_manager(
    tmp_path: Path,
    locks: tuple[str, ...],
    run: str,
    execute: str,
    target: str,
    scripts: tuple[str, ...],
) -> None:
    """Make dispatches package scripts and Vitest through the selected manager."""
    _web_and_zero(tmp_path)
    (tmp_path / "web/pnpm-lock.yaml").unlink()
    for lock in locks:
        (tmp_path / "web" / lock).touch()
    planned = subprocess.run(
        ["make", "-n", target], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    if target == "coverage-web":
        assert f"cd web && {execute} vitest run --coverage.enabled" in planned.stdout
    for script in scripts:
        assert f"cd web && {run} {script}" in planned.stdout.splitlines()


@pytest.mark.parametrize("input_name", ["bun.lock", "bunfig.toml"])
def test_the_shared_web_install_uses_bun_input_freshness(
    tmp_path: Path, input_name: str
) -> None:
    """GNU Make reinstalls for stale Bun inputs but reuses fresh modules."""
    _web_and_zero(tmp_path)
    web = tmp_path / "web"
    (web / "pnpm-lock.yaml").unlink()
    for name in ("package.json", "bun.lock", "bunfig.toml"):
        (web / name).touch()
        os.utime(web / name, (1, 1))
    os.utime(web / "node_modules", (2, 2))
    command = ["make", "-n", "-f", str(ROOT / "Makefile"), "services/zero/node_modules"]

    fresh = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert fresh.returncode == 0, fresh.stderr
    assert "install --frozen-lockfile" not in fresh.stdout

    os.utime(web / input_name, (3, 3))
    stale = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert stale.returncode == 0, stale.stderr
    assert "cd web && bun install --frozen-lockfile" in stale.stdout


def test_a_zero_dependency_added_after_linking_links_on_the_next_check(
    tmp_path: Path,
) -> None:
    """A package Zero comes to depend on that web has links on the next run, beside an
    installed one (a half-run `npm ci`), which is left as it is."""
    _web_and_zero(tmp_path)
    installed = tmp_path / "services/zero/node_modules/@rocicorp/zero"
    installed.mkdir(parents=True)
    (installed / "index.js").write_text("// zero's own\n")
    _link(tmp_path)
    (tmp_path / "web/node_modules/yaml").mkdir()
    manifest = tmp_path / "services/zero/package.json"
    package = json.loads(manifest.read_text())
    manifest.write_text(
        json.dumps({"dependencies": {**package["dependencies"], "yaml": "1"}})
    )
    _link(tmp_path)
    for name in ("zod", "yaml"):
        linked = tmp_path / "services/zero/node_modules" / name
        assert linked.resolve() == (tmp_path / "web/node_modules" / name).resolve()
    assert not installed.is_symlink()
    assert (installed / "index.js").read_text() == "// zero's own\n"


def test_an_npm_ci_in_zero_keeps_webs_packages(tmp_path: Path) -> None:
    """`npm ci` empties node_modules by removing each entry, which through a link to
    web's folder would delete web's packages; per-package links only unlink."""
    _web_and_zero(tmp_path)
    _link(tmp_path)
    # npm's own `ci` step (lib/commands/ci.js): rm each entry, recursive and forced.
    script = (
        "const fs = require('fs'); const p = 'services/zero/node_modules';"
        "for (const f of fs.readdirSync(p)) fs.rmSync(`${p}/${f}`, "
        "{recursive: true, force: true});"
    )
    subprocess.run(["node", "-e", script], cwd=tmp_path, check=True)
    for package in ("zod", "@rocicorp/zero"):
        assert (tmp_path / "web/node_modules" / package / "index.js").is_file()


def test_web_tests_link_the_zero_sources_before_vitest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A web test reaching services/zero runs with its packages linked, even when web's
    own packages are already installed."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "web/node_modules").mkdir(parents=True)
    (tmp_path / "web/src").mkdir()
    (tmp_path / "web/src/zero-reads.test.tsx").write_text("")
    commands: list[list[str]] = []
    monkeypatch.setattr(
        gate, "run", lambda command, **_kwargs: commands.append(command)
    )
    gate.execute(["web/src/zero-reads.test.tsx"], lint_web=False)
    assert commands == [
        ["make", "-f", str(gate.SHARED_MAKEFILE), "services/zero/node_modules"],
        ["pnpm", "exec", "vitest", "run", "src/zero-reads.test.tsx"],
    ]


def _installed_web(tree: Path) -> None:
    """A web folder whose packages (zod alone) are installed after its manifests."""
    (tree / "web").mkdir()
    for name in ("package.json", "pnpm-lock.yaml"):
        (tree / "web" / name).write_text("{}\n")
    (tree / "web/node_modules/zod").mkdir(parents=True)


def test_a_pushed_tree_whose_makefile_predates_the_zero_link_still_gets_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older branch's own Makefile has no link target, so the hook's makes it."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Makefile").write_text("lint-web:\n\ttrue\n")
    _installed_web(tmp_path)
    (tmp_path / "services/zero").mkdir(parents=True)
    (tmp_path / "services/zero/package.json").write_text(
        '{"dependencies": {"zod": "4.6.7"}}'
    )
    gate.ensure_web_dependencies()
    link = tmp_path / "services/zero/node_modules/zod"
    assert link.resolve() == (tmp_path / "web/node_modules/zod").resolve()


def test_a_pushed_tree_without_zero_needs_no_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tree from before Zero has no services/zero to link into, and is not refused."""
    monkeypatch.chdir(tmp_path)
    _installed_web(tmp_path)
    gate.ensure_web_dependencies()
    assert not (tmp_path / "services").exists()


def test_a_partial_zero_directory_without_its_manifest_needs_no_link(
    tmp_path: Path,
) -> None:
    """A partial tree with a Zero directory never tries to read a missing manifest."""
    _web_and_zero(tmp_path)
    zero = tmp_path / "services/zero"
    (zero / "package.json").unlink()
    linked = subprocess.run(
        ["make", "services/zero/node_modules"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert linked.returncode == 0, linked.stderr
    assert linked.stderr == ""
    assert not (zero / "node_modules").exists()


@pytest.mark.parametrize(
    ("lint_web", "linked_first"),
    [
        ("lint-web: web/node_modules\n", True),
        ("lint-web: web/node_modules services/zero/node_modules\n", False),
    ],
)
def test_only_a_tree_whose_web_lint_makes_no_zero_link_gets_the_hooks_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lint_web: str,
    linked_first: bool,
) -> None:
    """`tsc` reads Zero's sources: an older tree's lint-web makes no link, so the hook
    links first; a current one links itself, and a second pass would only repeat it."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Makefile").write_text(lint_web + "\tpnpm type-check\n")
    commands: list[list[str]] = []
    monkeypatch.setattr(
        gate, "run", lambda command, **_kwargs: commands.append(command)
    )
    monkeypatch.setattr(gate, "production_gate", lambda _: ("lint-web", "static"))
    gate.execute_gate([])
    link = ["make", "-f", str(gate.SHARED_MAKEFILE), "services/zero/node_modules"]
    expected = [link, ["make", "lint-web"]] if linked_first else [["make", "lint-web"]]
    assert commands == expected
