"""The Zero sources the web imports find web's packages through per-package links."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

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


def test_a_fresh_checkout_installs_web_before_linking(tmp_path: Path) -> None:
    """The hook may link ahead of an older tree's own web lint, before anything is
    installed, so the link target installs web's packages first."""
    _web_and_zero(tmp_path)
    shutil.rmtree(tmp_path / "web/node_modules")
    planned = subprocess.run(
        ["make", "-n", "services/zero/node_modules"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert planned.returncode == 0, planned.stderr
    install = planned.stdout.find("cd web && pnpm install --frozen-lockfile")
    assert 0 <= install < planned.stdout.find("ln -sfn")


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
