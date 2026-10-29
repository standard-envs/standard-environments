"""Exercise generated method order, handoff controls and technical output integrity."""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tomllib
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / "generator"))
import fetch_sources  # noqa: E402
import generate  # noqa: E402
import html_tools  # noqa: E402
import runtime  # noqa: E402
from methods import method  # noqa: E402

SOURCES = [
    source["id"]
    for source in json.loads((PACKAGE / "sources.lock.json").read_text())["sources"]
    if source["id"] != "ce-noslop"
]
HTML = (
    '<!doctype html><html><head><title>Original</title></head><body><h1 id="heading">Original '
    'words</h1><p id="copy">Useful facts.</p><svg id="chart"><text>42</text></svg><table '
    'id="table"><tr><td>42</td></tr></table></body></html>'
)


def setup_case(tmp_path: Path, framework: str, genre: str = "landing") -> tuple[Path, Path, Path, dict]:
    """Create a tiny runtime environment with the real method and locked source identities."""
    root, work, artifacts = [tmp_path / name for name in ["root", "work", "artifacts"]]
    (root / "input").mkdir(parents=True)
    work.mkdir()
    (root / "input/original.html").write_text(HTML)
    (work / "draft.html").write_text(HTML)
    stages, adaptations = method(framework, genre)
    lock = json.loads((PACKAGE / "sources.lock.json").read_text())
    selected = [
        source
        for source in lock["sources"]
        if source["id"] == framework or (framework == "editorial-skills" and source["id"] == "ce-noslop")
    ]
    runtime.write_json(root / "sources.lock.json", {"version": 1, "sources": selected})
    plan = {
        "task_id": f"writing-{genre}/{framework}",
        "framework": framework,
        "genre": genre,
        "stages": stages,
        "adaptations": adaptations,
    }
    runtime.write_json(root / "plan.json", plan)
    return root, work, artifacts, plan


def play(
    root: Path,
    work: Path,
    artifacts: Path,
    plan: dict,
    ready_round: int | None = 1,
    archive_publish: bool = False,
) -> tuple[dict, int]:
    """Run mechanical reference stages serially until the native continue control stops."""
    for index, current in enumerate(plan["stages"]):
        runtime.oracle(root, work, index)
        if current.get("boundary"):
            runtime.write_json(
                work / "controls" / f"{current['name']}.json",
                {"source_ready": current["round"] == ready_round, "reason": "Test source decision"},
            )
        runtime.collect(root, work, artifacts, index)
        rewards = runtime.verify(root, artifacts, index, root / "rewards")
        if rewards["continue"] == 0:
            return rewards, index
        if archive_publish:
            shutil.rmtree(artifacts)
    raise AssertionError("Missing stop boundary")


@pytest.mark.parametrize("framework", SOURCES)
@pytest.mark.parametrize("genre", ["landing", "article"])
def test_all_twelve_oracle_and_nop(tmp_path: Path, framework: str, genre: str) -> None:
    """All recipes accept a mechanical oracle and fail closed on empty nop handoffs."""
    root, work, artifacts, plan = setup_case(tmp_path / "oracle", framework, genre)
    rewards, index = play(root, work, artifacts, plan)
    assert rewards == {"output_integrity": 1, "continue": 0}
    assert plan["stages"][index]["boundary"]
    assert runtime.load(artifacts / "output/workflow.json")["completion_reason"] == "source_gate_met"
    root, work, artifacts, _ = setup_case(tmp_path / "nop", framework, genre)
    runtime.collect(root, work, artifacts, 0)
    assert runtime.verify(root, artifacts, 0, root / "rewards") == {"output_integrity": 0, "continue": 0}


@pytest.mark.parametrize("ready_round,reason", [(1, "source_gate_met"), (2, "source_gate_met"), (None, "round_cap")])
def test_early_stop_and_round_cap(tmp_path: Path, ready_round: int | None, reason: str) -> None:
    """Iterative tasks preserve round-one/two success and stop unresolved work at cap three."""
    root, work, artifacts, plan = setup_case(tmp_path, "writing-skills")
    rewards, index = play(root, work, artifacts, plan, ready_round)
    workflow = runtime.load(artifacts / "output/workflow.json")
    assert rewards == {"output_integrity": 1, "continue": 0}
    assert workflow["completion_reason"] == reason
    assert workflow["round"] == (ready_round or 3)
    assert len(list((artifacts / "rounds").iterdir())) == (ready_round or 3)
    assert workflow["grader_only_replay_supported"] is False
    assert index + 1 < len(plan["stages"]) if ready_round else index + 1 == len(plan["stages"])


@pytest.mark.parametrize("framework", ["editorial-skills", "writing-skills", "editorial-workflow", "marketingskills"])
def test_harbor_archives_publish_directory_between_steps(tmp_path: Path, framework: str) -> None:
    """Republish prior handoffs when native Harbor empties each step's artifact mount."""
    root, work, artifacts, plan = setup_case(tmp_path, framework)
    rewards, index = play(root, work, artifacts, plan, archive_publish=True)
    assert rewards == {"output_integrity": 1, "continue": 0}
    assert len(list((artifacts / "handoffs").glob("*.json"))) == index + 1
    assert (artifacts / "reports" / f"{plan['stages'][0]['name']}.md").is_file()


def test_invalid_handoff_is_published_after_harbor_clears_mount(tmp_path: Path) -> None:
    """Republish prior records and the invalid receipt after a failed stage."""
    root, work, artifacts, _ = setup_case(tmp_path, "editorial-workflow")
    runtime.oracle(root, work, 0)
    runtime.collect(root, work, artifacts, 0)
    shutil.rmtree(artifacts)
    runtime.oracle(root, work, 1)
    (work / "reports/drafting.md").unlink()

    runtime.collect(root, work, artifacts, 1)

    receipt = runtime.load(artifacts / "invalid-handoff.json")
    assert receipt["completion_reason"] == "invalid_handoff"
    assert runtime.load(root / "state/1.json") == receipt
    assert runtime.load(artifacts / "handoffs/1.json") == receipt
    assert runtime.load(artifacts / "handoffs/0.json")["valid"] is True
    assert (artifacts / "reports/coordinator.md").is_file()


def test_collector_retains_nested_proofs_and_skips_unsafe_files(tmp_path: Path) -> None:
    """Retain nested browser evidence while excluding oversized, unsupported and linked files."""
    root, work, artifacts, _ = setup_case(tmp_path, "wordcraft")
    runtime.oracle(root, work, 0)
    proofs = work / "proofs"
    (proofs / "desktop").mkdir(parents=True)
    (proofs / "desktop/page.png").write_bytes(b"raster screenshot evidence")
    (proofs / "desktop/browser-checks.json").write_text('{"viewport":[1440,1100]}')
    (proofs / "mobile.webp").write_bytes(b"mobile screenshot evidence")
    (proofs / "unsafe.svg").write_text('<svg onload="bad()"/>')
    with (proofs / "oversized.jpg").open("wb") as output:
        output.truncate(runtime.LIMIT + 1)
    outside = tmp_path / "private.json"
    outside.write_text('{"private":true}')
    (proofs / "linked.json").symlink_to(outside)
    (proofs / "directory-link").symlink_to(tmp_path, target_is_directory=True)
    (work / "legacy.png").write_bytes(b"legacy root screenshot")
    runtime.collect(root, work, artifacts, 0)
    assert runtime.verify(root, artifacts, 0, root / "rewards")["output_integrity"] == 1
    snapshot = artifacts / "stages/author"
    retained = {
        path.relative_to(snapshot / "proofs").as_posix() for path in (snapshot / "proofs").rglob("*") if path.is_file()
    }
    assert retained == {"desktop/page.png", "desktop/browser-checks.json", "mobile.webp"}
    assert (snapshot / "proofs/desktop/browser-checks.json").read_bytes() == (
        proofs / "desktop/browser-checks.json"
    ).read_bytes()
    assert (snapshot / "legacy.png").read_bytes() == b"legacy root screenshot"


@pytest.mark.parametrize("maximum_files,maximum_bytes,expected", [(2, 100, 2), (64, 5, 1)])
def test_proof_retention_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maximum_files: int, maximum_bytes: int, expected: int
) -> None:
    """Bound retained proof count and total bytes without adding a visual-quality gate."""
    work = tmp_path / "work"
    proofs = work / "proofs"
    proofs.mkdir(parents=True)
    for name in ["a.png", "b.json", "c.webp"]:
        (proofs / name).write_bytes(b"123")
    monkeypatch.setattr(runtime, "MAX_PROOF_FILES", maximum_files)
    monkeypatch.setattr(runtime, "MAX_PROOF_BYTES", maximum_bytes)
    snapshot = tmp_path / "snapshot"
    runtime.retain_proofs(work, snapshot)
    assert len(list((snapshot / "proofs").glob("*"))) == expected


@pytest.mark.parametrize("corruption", ["missing", "string", "exception", "mutated-draft", "missing-report"])
def test_invalid_handoffs(tmp_path: Path, corruption: str) -> None:
    """Missing controls, malformed input and mutated reviewers cannot become success."""
    framework = "writing-skills" if corruption == "mutated-draft" else "wordcraft"
    root, work, artifacts, plan = setup_case(tmp_path, framework)
    runtime.oracle(root, work, 0)
    if corruption == "missing":
        (work / "controls/author.json").unlink()
    elif corruption == "string":
        runtime.write_json(work / "controls/author.json", {"source_ready": "true", "reason": "bad"})
    elif corruption == "exception":
        (work / "changes.json").write_text("not json")
    elif corruption == "missing-report":
        (work / "reports/author.md").unlink()
    else:
        runtime.collect(root, work, artifacts, 0)
        runtime.oracle(root, work, 1)
        (work / "draft.html").write_text(HTML.replace("Useful facts", "Changed facts"))
    index = 1 if corruption == "mutated-draft" else 0
    runtime.collect(root, work, artifacts, index)
    assert runtime.verify(root, artifacts, index, root / "rewards") == {"output_integrity": 0, "continue": 0}
    receipt = runtime.load(artifacts / "handoffs" / f"{index}.json")
    assert receipt["completion_reason"] == "invalid_handoff"
    assert runtime.load(artifacts / "invalid-handoff.json") == receipt
    assert runtime.load(root / "state" / f"{index}.json") == receipt
    if corruption == "exception":
        assert runtime.load(artifacts / "output/workflow.json")["completion_reason"] == "invalid_handoff"


def test_changes_and_provenance(tmp_path: Path) -> None:
    """Anchored exact quotes and output hashes must match their actual retained HTML."""
    root, work, artifacts, plan = setup_case(tmp_path, "wordcraft")
    runtime.oracle(root, work, 0)
    (work / "draft.html").write_text(HTML.replace("Original words", "Clear words"))
    change = {
        "id": "change-001",
        "original_anchor": "heading",
        "revised_anchor": "heading",
        "original_quote": "Original words",
        "revised_quote": "Clear words",
        "reason": "Use direct words",
        "source_references": ["wordcraft/skills/wordcraft/SKILL.md"],
    }
    runtime.write_json(work / "changes.json", {"changes": [change]})
    runtime.collect(root, work, artifacts, 0)
    assert runtime.verify(root, artifacts, 0, root / "rewards")["output_integrity"] == 1
    bundle = artifacts / "output"
    runtime.write_json(bundle / "changes.json", {"changes": [{**change, "revised_quote": "Invented"}]})
    with pytest.raises(ValueError, match="Quote does not match"):
        runtime.validate_bundle(bundle, root / "input/original.html", runtime.load(root / "sources.lock.json"), plan)
    runtime.write_json(bundle / "changes.json", {"changes": [change]})
    (bundle / "revised.html").write_text(HTML)
    assert runtime.verify(root, artifacts, 0, root / "rewards")["output_integrity"] == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", "bad id"),
        ("id", "-leading-punctuation"),
        ("id", "x" * 129),
        ("id", "trailing-newline\n"),
        ("reason", 42),
        ("reason", {"text": "Not a string"}),
        ("title", 42),
        ("title", None),
        ("original_anchor", ["heading"]),
        ("source_references", [42]),
    ],
)
def test_change_fields_match_viewer_contract(tmp_path: Path, field: str, value: object) -> None:
    """Reject malformed change fields before an integrity-ready bundle reaches the viewer."""
    root, work, artifacts, plan = setup_case(tmp_path, "wordcraft")
    runtime.oracle(root, work, 0)
    runtime.collect(root, work, artifacts, 0)
    change = {
        "id": "change-001",
        "original_anchor": "heading",
        "revised_anchor": "heading",
        "original_quote": "Original words",
        "revised_quote": "Original words",
        "reason": "Preserve the concrete opening",
        "source_references": ["wordcraft/skills/wordcraft/SKILL.md"],
        field: value,
    }
    runtime.write_json(artifacts / "output/changes.json", {"changes": [change]})
    provenance = runtime.load(artifacts / "output/provenance.json")
    provenance["output_sha256"]["changes.json"] = runtime.digest(artifacts / "output/changes.json")
    runtime.write_json(artifacts / "output/provenance.json", provenance)
    with pytest.raises(ValueError):
        runtime.validate_bundle(
            artifacts / "output", root / "input/original.html", runtime.load(root / "sources.lock.json"), plan
        )


def test_change_id_limit_and_optional_title(tmp_path: Path) -> None:
    """Accept viewer-compatible maximum-length IDs and optional string titles."""
    root, work, artifacts, _ = setup_case(tmp_path, "wordcraft")
    runtime.oracle(root, work, 0)
    runtime.write_json(
        work / "changes.json",
        {
            "changes": [
                {
                    "id": "A" + "x_.-" * 31 + "xyz",
                    "title": "Opening",
                    "original_anchor": "heading",
                    "revised_anchor": "heading",
                    "original_quote": "Original words",
                    "revised_quote": "Original words",
                    "reason": "Preserve the concrete opening",
                    "source_references": ["wordcraft/skills/wordcraft/SKILL.md"],
                }
            ]
        },
    )
    runtime.collect(root, work, artifacts, 0)
    assert runtime.verify(root, artifacts, 0, root / "rewards")["output_integrity"] == 1


@pytest.mark.parametrize(
    "payload",
    [
        "<script>alert(1)</script>",
        '<img src="https://example.com/a.png">',
        pytest.param(
            '<img srcset="data:image/png;base64,aW1hZ2U= 1x, https://evil.invalid/x.png 2x">',
            id="srcset-mixed-https",
        ),
        pytest.param(
            '<source srcset="data:image/png;base64,aW1hZ2U= 1x, //evil.invalid/x.png 2x">',
            id="srcset-mixed-protocol-relative",
        ),
        pytest.param('<img srcset="data:image/png;base64,aW1hZ2U= 1x">', id="srcset-inline-only"),
        '<svg onload="alert(1)"></svg>',
        '<style>@import "https://example.com/x.css";</style>',
        '<meta http-equiv="refresh" content="0;url=https://example.com">',
        '<svg><a id="animated-link" href="#copy"><animate attributeName="href" '
        'values="https://evil.invalid/x"/></a></svg>',
        '<svg><set attributeName="href" to="https://evil.invalid/x"/></svg>',
        '<svg><animateColor attributeName="fill" values="red;blue"/></svg>',
        '<svg><animateMotion path="M 0 0 L 100 100"/></svg>',
        '<svg><animateTransform attributeName="transform" type="rotate"/></svg>',
        '<svg><discard begin="1s"/></svg>',
        "<svg><foreignObject><p>HTML island</p></foreignObject></svg>",
        r'<style>@im\70ort "\68ttps://evil.invalid/x.css";</style>',
        r'<style>#copy { background: u\72l("\68ttps://evil.invalid/x.png"); }</style>',
        r'<p style="background:u\72l(\68ttps://evil.invalid/x.png)">Copy</p>',
        r'<svg><rect fill="u\72l(\68ttps://evil.invalid/x.svg#paint)"/></svg>',
        '<style>@im/**/port "https://evil.invalid/x.css";</style>',
        '<style>#copy { background: u\\\nrl("https://evil.invalid/x.png"); }</style>',
        '<style>#copy { background: url("missing.png"); }</style>',
        '<p style="background:url(//evil.invalid/x.png)">Copy</p>',
        '<style>#copy { background: image-set("https://evil.invalid/x.png" 1x); }</style>',
        r'<p style="background:-webkit-im\61ge-set(url(#copy) 1x)">Copy</p>',
    ],
)
def test_active_html_rejected(payload: str) -> None:
    """Output integrity rejects active content and external render dependencies."""
    with pytest.raises(ValueError):
        runtime.Document(HTML.replace("</body>", payload + "</body>"))


@pytest.mark.parametrize(
    "payload",
    [
        '<svg><defs><linearGradient id="gradient"/></defs><rect fill="url(#gradient)"/></svg>',
        '<style>#copy { color: red; background: url("#gradient"); }</style>',
        r'<p style="color:r\65 d; filter:u\72l(\23 gradient)">Copy</p>',
        '<style>#copy { background:url("data:image/gif;base64,'
        'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"); }</style>',
        '<p style="background:url(data:image/gif;base64,'
        'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7)">Copy</p>',
    ],
)
def test_static_html_css_retained(payload: str) -> None:
    """Retain static SVG fragments, ordinary escaped CSS and inline raster images."""
    document = runtime.Document(HTML.replace("</body>", payload + "</body>"))
    assert document.ids["copy"] == "Useful facts."


def test_method_order_and_complete_sources() -> None:
    """Preserve actual phases, reviewer lenses and source-scoped companion dependencies."""
    lock = runtime.load(PACKAGE / "sources.lock.json")
    for framework in SOURCES:
        for genre in ["landing", "article"]:
            stages, adaptations = method(framework, genre)
            assert len({s["name"] for s in stages}) == len(stages)
            assert max(s.get("round", 1) for s in stages) <= 3
            assert stages[-1]["boundary"]
            selected = [
                s
                for s in lock["sources"]
                if s["id"] == framework or (framework == "editorial-skills" and s["id"] == "ce-noslop")
            ]
            paths = {f"{s['id']}/{path}" for s in selected for path in s["files"]}
            assert all(path in paths for stage in stages for path in stage["reads"])
            assert bool(any("ce-noslop" in path for stage in stages for path in stage["reads"])) == (
                framework == "editorial-skills"
            )
            assert adaptations
    stages, _ = method("editorial-skills", "article")
    assert [s["name"] for s in stages] == ["context"] + [
        f"{name}-{phase}"
        for name in ["structural", "development", "line", "copy", "proof"]
        for phase in ["diagnosis", "resolution"]
    ]
    stages, _ = method("the-elements-of-style", "article")
    assert any(path.endswith("elements-of-style.md") for path in stages[0]["reads"])


def test_fetch_rejects_hash_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Selected-source image fetch fails instead of accepting changed upstream bytes."""
    source = {
        "id": "source",
        "repository": "https://github.com/a/b",
        "commit": "a" * 40,
        "files": {"skill.md": "0" * 64},
    }
    runtime.write_json(tmp_path / "lock.json", {"sources": [source]})
    file = tmp_path / "response"
    file.write_bytes(b"unexpected")
    monkeypatch.setattr(fetch_sources, "urlopen", lambda *args, **kwargs: file.open("rb"))
    with pytest.raises(ValueError, match="digest mismatch"):
        fetch_sources.fetch(tmp_path / "lock.json", tmp_path / "sources")


def test_block_tools_preserve_opaque_assets() -> None:
    """HTML block indexing retains exact original spans and never needs image decoding."""
    data = HTML.replace("</body>", '<img id="opaque" src="data:image/png;base64,aW1hZ2U="></body>')
    blocks = html_tools.Blocks(data).blocks
    assert blocks["heading"]["text"] == "Original words"
    block = blocks["heading"]
    assert data[block["start"] : block["end"]] == '<h1 id="heading">Original words</h1>'
    assert "aW1hZ2U=" in data


@pytest.mark.parametrize("genre", ["landing", "article"])
def test_block_tools_on_actual_frozen_html(genre: str) -> None:
    """Index and validate actual frozen pages without colliding with HTMLParser state."""
    data = (PACKAGE / "inputs" / genre / "original.html").read_text()
    runtime.Document(data)
    blocks = html_tools.Blocks(data).blocks
    assert any(anchor.startswith("ge-block-") for anchor in blocks)
    for block in blocks.values():
        snippet = data[block["start"] : block["end"]]
        assert snippet.startswith("<")
        assert snippet.endswith(">")
    assert len(data.encode()) <= runtime.LIMIT


def test_committed_recipes_and_native_schema(tmp_path: Path) -> None:
    """Regeneration is byte-stable and native Harbor parses all twelve task contracts."""
    generate.generate(tmp_path / "tasks")
    assert generate.tree(tmp_path / "tasks") == generate.tree(PACKAGE / "tasks")
    configs = sorted((PACKAGE / "tasks").glob("*/*/task.toml"))
    assert len(configs) == 12
    for path in configs:
        config = tomllib.loads(path.read_text())
        assert config["metadata"]["ge"]["evaluation_mode"] == "human_preference"
        assert all(step["min_reward"] == {"continue": 1} for step in config["steps"])
        assert all(
            "model_name" not in step["agent"] and not step["agent"]["resume_trajectory"] for step in config["steps"]
        )
        assert config["ge"]["profile_version"] == "1"
        assert (path.parent / "tests/Dockerfile").read_text().startswith(f"FROM {generate.PYTHON}\n")
        for index, step in enumerate(config["steps"]):
            assert step["verifier"]["env"]["WRITING_STAGE"] == str(index)
            assert (
                (path.parent / "steps" / step["name"] / "instruction.md")
                .read_text()
                .startswith("<!-- harbor-canary GUID ")
            )
        if importlib.util.find_spec("harbor"):
            from harbor.models.task.config import TaskConfig
            from harbor.models.task.paths import TaskPaths
            from harbor.models.task.task import Task
            from harbor.models.task.verifier_mode import resolve_verifier_environment_definition

            parsed = TaskConfig.model_validate(config)
            assert Task.is_valid_dir(path.parent)
            for step in parsed.steps or []:
                definition = resolve_verifier_environment_definition(parsed, TaskPaths(path.parent), step)
                assert definition is not None
                assert definition.bundled_tests
                assert definition.directory == path.parent / "tests"
                assert definition.config.workdir == "/tests"


@pytest.mark.parametrize("invalid", ["article-html", "source-reference"])
def test_invalid_generation_preserves_existing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    """Invalid late genre/source inputs leave existing generated task bytes untouched."""
    root = tmp_path / "package"
    for folder in ["generator", "prompts"]:
        shutil.copytree(PACKAGE / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(PACKAGE / "output-contract.json", root / "output-contract.json")
    lock = runtime.load(PACKAGE / "sources.lock.json")
    if invalid == "source-reference":
        source = next(item for item in lock["sources"] if item["id"] == "editorial-workflow")
        del source["files"]["skills/editorial-argument-reviewer/SKILL.md"]
    runtime.write_json(root / "sources.lock.json", lock)
    for genre in ["landing", "article"]:
        inputs = root / "inputs" / genre
        inputs.mkdir(parents=True)
        html = HTML
        if invalid == "article-html" and genre == "article":
            html = html.replace("</body>", "<script>bad()</script></body>")
        (inputs / "original.html").write_text(html)
        (inputs / "brief.md").write_text("Frozen reader brief.\n")
        runtime.write_json(inputs / "manifest.json", {})
    output = tmp_path / "generated"
    output.mkdir()
    (output / "existing-task.txt").write_bytes(b"previous valid task bytes\n")
    before = generate.tree(output)
    monkeypatch.setattr(generate, "ROOT", root)
    monkeypatch.setattr(sys, "argv", ["generate.py", "--output", str(output)])
    expected = "Forbidden HTML tag" if invalid == "article-html" else "Unpinned stage instructions"
    with pytest.raises(ValueError, match=expected):
        generate.main()
    assert generate.tree(output) == before


def test_all_twelve_cli_profile_ready() -> None:
    """Every recipe meets the CLI structure/profile/canary portion of partial validation."""
    from ge_cli import _profile

    tasks = sorted((PACKAGE / "tasks").glob("*/*/task.toml"))
    assert len(tasks) == 12
    for path in tasks:
        findings = [*_profile.check_structure(path.parent), *_profile.check_profile(path.parent)]
        assert all(finding.ok for finding in findings), [(finding.name, finding.detail) for finding in findings]
        assert _profile.check_canary(path.parent).ok
