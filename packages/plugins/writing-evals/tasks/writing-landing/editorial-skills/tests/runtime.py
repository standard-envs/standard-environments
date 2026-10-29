"""Collect handoffs and validate output integrity without judging writing quality."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path

LIMIT = 4 * 1024 * 1024
MAX_PROOF_FILES = 64
MAX_PROOF_BYTES = 4 * LIMIT
FILES = ["original.html", "revised.html", "changes.json", "provenance.json", "workflow.json"]
ACTIVE_SVG = {"animate", "animatecolor", "animatemotion", "animatetransform", "set", "discard", "foreignobject"}
CSS_REFERENCE_ATTRIBUTES = {
    "style",
    "fill",
    "stroke",
    "filter",
    "clip-path",
    "mask",
    "cursor",
    "marker-start",
    "marker-mid",
    "marker-end",
}


def digest(path: Path) -> str:
    """Return the SHA256 of a file's exact bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: object) -> None:
    """Write stable JSON with a trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def load(path: Path) -> dict:
    """Read a JSON object, rejecting arrays and scalar controls."""
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(f"Expected JSON object: {path.name}")
    return value


def css_unescape(match: re.Match[str]) -> str:
    """Decode one CSS hexadecimal or escaped-character token."""
    if match.group(1) is None:
        return match.group(2)
    codepoint = int(match.group(1), 16)
    if not codepoint or codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
        return "\ufffd"
    return chr(codepoint)


def validate_css(css: str) -> None:
    """Reject decoded CSS imports and every nonembedded rendering dependency."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"\\(?:\r\n|[\n\r\f])", "", css)
    css = re.sub(r"\\([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?|\\([^\r\n\f])", css_unescape, css)
    if re.search(r"@import\b|\b(?:-webkit-)?image-set\s*\(", css, re.I):
        raise ValueError("HTML CSS has an import or image-set dependency")
    urls = re.compile(r"\burl\s*\((.*?)\)", re.I | re.S)
    for match in urls.finditer(css):
        target = match.group(1).strip()
        if target[:1] in {"'", '"'} and target[-1:] == target[:1]:
            target = target[1:-1]
        if target.startswith("#") and len(target) > 1:
            continue
        if re.fullmatch(r"data:image/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+", target, re.I):
            continue
        raise ValueError("HTML CSS has an external or unsupported render dependency")
    if re.search(r"\burl\s*\(", urls.sub("", css), re.I):
        raise ValueError("HTML CSS has an invalid resource URL")


class Document(HTMLParser):
    """Index HTML element text and reject active or external render dependencies."""

    def __init__(self, data: str) -> None:
        """Parse a complete HTML document and index its stable IDs."""
        super().__init__(convert_charrefs=True)
        self.ids: dict[str, str] = {}
        self.stack: list[tuple[str, str | None]] = []
        self.tags: list[str] = []
        self.css: list[str] = []
        self.feed(data)
        if not {"html", "head", "body"}.issubset(self.tags) or not self.ids:
            raise ValueError("Expected complete HTML with stable element IDs")
        for css in self.css:
            validate_css(css)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Validate rendering attributes and retain ancestor anchors."""
        self.tags.append(tag)
        attributes = dict(attrs)
        canonical = tag == "link" and attributes.get("rel") == "canonical"
        if tag in {"script", "iframe", "object", "embed", "form", "base"} | ACTIVE_SVG or (
            tag == "link" and not canonical
        ):
            raise ValueError(f"Forbidden HTML tag: {tag}")
        if tag == "meta" and attributes.get("http-equiv", "").lower() == "refresh":
            raise ValueError("Active HTML refresh")
        for key, value in attrs:
            value = (value or "").strip()
            if key == "srcset":
                raise ValueError("HTML srcset is unsupported")
            if key in CSS_REFERENCE_ATTRIBUTES:
                self.css.append(value)
            if key.lower().startswith("on") or key in {"srcdoc", "action", "formaction"}:
                raise ValueError("Active HTML attribute")
            render_reference = key in {"src", "poster", "xlink:href"} or (
                key == "href" and tag != "a" and not canonical
            )
            if (
                render_reference
                and value
                and not value.startswith("#")
                and not re.match(r"data:image/(png|jpeg|gif|webp);base64,", value)
            ):
                raise ValueError("External or unsupported render dependency")
            if (
                key == "href"
                and re.match(r"(?:javascript|vbscript|data):", value, re.I)
                and not re.match(r"data:image/(png|jpeg|gif|webp);base64,", value)
            ):
                raise ValueError("Active link")
        anchor = attributes.get("id")
        if anchor:
            if anchor in self.ids:
                raise ValueError(f"Duplicate element ID: {anchor}")
            self.ids[anchor] = ""
        if tag not in {"area", "br", "col", "hr", "img", "input", "meta", "param", "source", "track", "wbr"}:
            self.stack.append((tag, anchor))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Handle SVG and HTML self-closing elements without leaving ancestors open."""
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        """Pop the matching open element and its descendants."""
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                self.stack = self.stack[:index]
                break

    def handle_data(self, data: str) -> None:
        """Add visible descendant text to each current anchor."""
        if any(tag == "style" for tag, _ in self.stack):
            self.css.append(data)
        if any(tag in {"style", "title"} for tag, _ in self.stack):
            return
        for _, anchor in self.stack:
            if anchor:
                self.ids[anchor] += data


def normalized(text: str) -> str:
    """Collapse HTML display whitespace for quote comparison."""
    return " ".join(text.split())


def safe_file(path: Path, root: Path) -> bool:
    """Accept only ordinary files resolved beneath the agent workspace."""
    return path.is_file() and not path.is_symlink() and root.resolve() in path.resolve().parents


def retain_proofs(work: Path, snapshot: Path) -> None:
    """Retain bounded regular raster screenshots and JSON from the designated proof tree."""
    proofs = work / "proofs"
    if proofs.is_symlink() or not proofs.is_dir():
        return
    count = 0
    total = 0
    for source in sorted(proofs.rglob("*")):
        if count >= MAX_PROOF_FILES:
            break
        if source.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".json"} or not safe_file(source, proofs):
            continue
        ancestors = [source, *source.parents]
        if any(path.is_symlink() for path in ancestors if path == proofs or proofs in path.parents):
            continue
        size = source.stat().st_size
        if size > LIMIT or total + size > MAX_PROOF_BYTES:
            continue
        target = snapshot / "proofs" / source.relative_to(proofs)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        count += 1
        total += size


def validate_bundle(bundle: Path, baseline: Path, lock: dict, plan: dict) -> None:
    """Validate complete artifacts, anchored explanations and bound provenance."""
    for name in FILES:
        path = bundle / name
        if not path.is_file() or not 0 < path.stat().st_size <= LIMIT:
            raise ValueError(f"Missing, empty or oversized output: {name}")
    if digest(bundle / "original.html") != digest(baseline):
        raise ValueError("Original does not match frozen baseline")
    original = Document((bundle / "original.html").read_text())
    revised = Document((bundle / "revised.html").read_text())
    entries = load(bundle / "changes.json").get("changes")
    if not isinstance(entries, list):
        raise ValueError("Missing changes array")
    seen = set()
    source_paths = {f"{s['id']}/{name}" for s in lock["sources"] for name in s["files"]}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Expected change object")
        identifier = entry.get("id")
        if (
            not isinstance(identifier, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", identifier)
            or identifier in seen
        ):
            raise ValueError("Missing, invalid or duplicate change ID")
        if "title" in entry and not isinstance(entry["title"], str):
            raise ValueError("Change title must be a string")
        seen.add(identifier)
        for label, document in [("original", original), ("revised", revised)]:
            anchor, quote = entry.get(f"{label}_anchor"), entry.get(f"{label}_quote")
            if (
                not isinstance(anchor, str)
                or anchor not in document.ids
                or not isinstance(quote, str)
                or not normalized(quote)
            ):
                raise ValueError(f"Missing {label} anchor/quote")
            if normalized(quote) not in normalized(document.ids[anchor]):
                raise ValueError(f"Quote does not match {label} anchored text")
        references = entry.get("source_references")
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip() or not isinstance(references, list) or not references:
            raise ValueError("Missing change reason/source references")
        if any(not isinstance(ref, str) or ref.split("#")[0] not in source_paths for ref in references):
            raise ValueError("Unknown source reference")
    if digest(bundle / "revised.html") != digest(baseline) and not entries:
        raise ValueError("Changed HTML has no explanation")
    provenance = load(bundle / "provenance.json")
    if provenance.get("baseline_sha256") != digest(baseline) or provenance.get("sources") != lock["sources"]:
        raise ValueError("Provenance baseline/source mismatch")
    expected = {
        name: digest(bundle / name) for name in ["original.html", "revised.html", "changes.json", "workflow.json"]
    }
    if provenance.get("output_sha256") != expected or provenance.get("adaptations") != plan["adaptations"]:
        raise ValueError("Output provenance mismatch")


def _snapshot_stage(
    root: Path,
    work: Path,
    retained: Path,
    state: Path,
    index: int,
    current: dict,
    plan: dict,
    receipt: dict,
) -> None:
    """Validate and retain this stage's ordered handoff evidence."""
    if index and not load(state / f"{index - 1}.json")["valid"]:
        raise ValueError("Invalid predecessor handoff")
    name = current["name"]
    report = work / "reports" / f"{name}.md"
    if not safe_file(report, work) or not report.read_text().strip():
        raise ValueError("Missing substantive role report")
    if not safe_file(work / "draft.html", work):
        raise ValueError("Missing ordinary draft file")
    saved_report = retained / "reports" / report.name
    saved_report.parent.mkdir(exist_ok=True)
    shutil.copyfile(report, saved_report)
    previous = load(state / f"{index - 1}.json") if index else {}
    current_hash = digest(work / "draft.html")
    if current["kind"] in {"review", "diagnosis", "context"}:
        expected = previous.get("draft_sha256", digest(root / "input/original.html"))
        if current_hash != expected:
            raise ValueError("Read-only role mutated the draft")
    if current["kind"] == "review":
        round_draft = work / "rounds" / str(current["round"]) / "draft.html"
        if digest(round_draft) != current_hash:
            raise ValueError("Reviewer round snapshot mutated")
    snapshot = retained / "stages" / name
    snapshot.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(work / "draft.html", snapshot / "draft.html")
    for item in [
        "changes.json",
        ".agents/editorial-context.md",
        "status.md",
        "brief.md",
        "angle.md",
        "outline.md",
        "research/sources.md",
        "research/voice-packet.md",
        "research/dossier.md",
        "revision.md",
        "package.md",
    ]:
        source = work / item
        if safe_file(source, work):
            target = snapshot / item
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    if plan["framework"] == "editorial-skills" and not safe_file(work / ".agents/editorial-context.md", work):
        raise ValueError("Missing editorial context handoff")
    if plan["framework"] == "editorial-workflow":
        required = [
            "status.md",
            "brief.md",
            "angle.md",
            "outline.md",
            "research/sources.md",
            "research/voice-packet.md",
            "research/dossier.md",
        ]
        if any(not safe_file(work / item, work) or not (work / item).read_text().strip() for item in required):
            raise ValueError("Missing coordinator evidence handoff")
    for source in sorted(work.glob("*.png")):
        if safe_file(source, work) and source.stat().st_size <= LIMIT:
            target = snapshot / source.name
            shutil.copyfile(source, target)
    retain_proofs(work, snapshot)
    receipt.update(valid=True, draft_sha256=current_hash, report_sha256=digest(saved_report))


def _package_boundary(
    root: Path,
    work: Path,
    retained: Path,
    index: int,
    current: dict,
    plan: dict,
    receipt: dict,
) -> None:
    """Build and validate the completion bundle for a boundary stage."""
    name = current["name"]
    if not safe_file(work / "changes.json", work) or not safe_file(work / "controls" / f"{name}.json", work):
        raise ValueError("Missing ordinary boundary changes/controls")
    controls = load(work / "controls" / f"{name}.json")
    if (
        type(controls.get("source_ready")) is not bool
        or not isinstance(controls.get("reason"), str)
        or not controls["reason"].strip()
    ):
        raise ValueError("Missing source readiness controls")
    bundle = retained / "output"
    bundle.mkdir(exist_ok=True)
    shutil.copyfile(root / "input/original.html", bundle / "original.html")
    shutil.copyfile(work / "draft.html", bundle / "revised.html")
    shutil.copyfile(work / "changes.json", bundle / "changes.json")
    ready = controls["source_ready"]
    capped = current["round"] == current["cap"]
    reason = "source_gate_met" if ready else "round_cap" if capped else None
    workflow = {
        "version": 1,
        "completion_reason": reason,
        "round": current["round"],
        "round_cap": current["cap"],
        "source_ready": ready,
        "source_reason": controls["reason"],
        "adaptations": plan["adaptations"],
        "stages": [s["name"] for s in plan["stages"][: index + 1]],
        "grader_only_replay_supported": False,
    }
    write_json(bundle / "workflow.json", workflow)
    lock = load(root / "sources.lock.json")
    provenance = {
        "version": 1,
        "task_id": plan["task_id"],
        "baseline_sha256": digest(root / "input/original.html"),
        "sources": lock["sources"],
        "adaptations": plan["adaptations"],
        "output_sha256": {f: digest(bundle / f) for f in FILES if f != "provenance.json"},
    }
    write_json(bundle / "provenance.json", provenance)
    validate_bundle(bundle, root / "input/original.html", lock, plan)
    receipt.update(
        output_integrity=1,
        **{"continue": int(not (ready or capped))},
        completion_reason=reason,
    )
    destination = retained / "rounds" / str(current["round"])
    shutil.copytree(bundle, destination, dirs_exist_ok=True)


def _freeze_round(work: Path, current: dict) -> None:
    """Freeze the requested draft after its collection boundary completes."""
    if current.get("freeze_round") and current["freeze_round"] <= 3:
        destination = work / "rounds" / str(current["freeze_round"])
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(work / "draft.html", destination / "draft.html")


def _record_invalid_handoff(retained: Path, current: dict, receipt: dict, exc: Exception) -> None:
    """Record failure without losing a boundary workflow already written."""
    receipt.update(
        valid=False,
        output_integrity=0,
        **{"continue": 0},
        completion_reason="invalid_handoff",
        error=f"{type(exc).__name__}: {exc}",
    )
    write_json(retained / "invalid-handoff.json", receipt)
    if current.get("boundary") and (retained / "output/workflow.json").is_file():
        workflow = load(retained / "output/workflow.json")
        workflow["completion_reason"] = "invalid_handoff"
        write_json(retained / "output/workflow.json", workflow)


def _publish_handoffs(retained: Path, published: Path) -> None:
    """Replace the artifact mount with the complete retained handoff tree."""
    if published.exists():
        shutil.rmtree(published)
    shutil.copytree(retained, published)


def collect(root: Path, work: Path, artifacts: Path, index: int) -> None:
    """Snapshot a completed role and package every possible completion boundary."""
    published = artifacts
    retained = root / "retained"
    plan = load(root / "plan.json")
    current = plan["stages"][index]
    receipt: dict = {"stage": current["name"], "index": index, "valid": False}
    state = root / "state"
    state.mkdir(exist_ok=True)
    records = retained / "handoffs"
    records.mkdir(parents=True, exist_ok=True)
    try:
        _snapshot_stage(root, work, retained, state, index, current, plan, receipt)
        if current.get("boundary"):
            _package_boundary(root, work, retained, index, current, plan, receipt)
        else:
            receipt.update(output_integrity=0, **{"continue": 1})
        _freeze_round(work, current)
    except Exception as exc:
        _record_invalid_handoff(retained, current, receipt, exc)
    write_json(state / f"{index}.json", receipt)
    write_json(records / f"{index}.json", receipt)
    _publish_handoffs(retained, published)


def verify(root: Path, artifacts: Path, index: int, reward_dir: Path) -> dict:
    """Independently recheck collected bytes and emit fail-closed control rewards."""
    reward_dir.mkdir(parents=True, exist_ok=True)
    rewards = {"output_integrity": 0, "continue": 0}
    try:
        plan = load(root / "plan.json")
        current = plan["stages"][index]
        for number in range(index + 1):
            record = load(artifacts / "handoffs" / f"{number}.json")
            stage_name = plan["stages"][number]["name"]
            if record.get("index") != number or record.get("stage") != stage_name or record.get("valid") is not True:
                raise ValueError("Missing or invalid ordered stage receipt")
            if digest(artifacts / "reports" / f"{stage_name}.md") != record["report_sha256"]:
                raise ValueError("Role report digest mismatch")
            if digest(artifacts / "stages" / stage_name / "draft.html") != record["draft_sha256"]:
                raise ValueError("Draft snapshot digest mismatch")
        if current.get("boundary"):
            validate_bundle(artifacts / "output", root / "input/original.html", load(root / "sources.lock.json"), plan)
            workflow = load(artifacts / "output/workflow.json")
            if (
                type(workflow.get("source_ready")) is not bool
                or workflow.get("round") != current["round"]
                or workflow.get("round_cap") != current["cap"]
            ):
                raise ValueError("Workflow controls mismatch")
            ready, capped = workflow["source_ready"], current["round"] == current["cap"]
            expected_reason = "source_gate_met" if ready else "round_cap" if capped else None
            if workflow.get("completion_reason") != expected_reason:
                raise ValueError("Completion reason mismatch")
            rewards = {"output_integrity": 1, "continue": int(not (ready or capped))}
        else:
            rewards["continue"] = 1
    except Exception as exc:
        write_json(
            reward_dir / "integrity-error.json",
            {"completion_reason": "invalid_handoff", "error": f"{type(exc).__name__}: {exc}"},
        )
    write_json(reward_dir / "reward.json", rewards)
    return rewards


def oracle(root: Path, work: Path, index: int) -> None:
    """Produce a mechanical reference handoff, without claiming editorial quality."""
    plan = load(root / "plan.json")
    current = plan["stages"][index]
    (work / "reports").mkdir(parents=True, exist_ok=True)
    (work / "reports" / f"{current['name']}.md").write_text("Mechanical oracle handoff; no writing-quality claim.\n")
    if plan["framework"] == "editorial-skills":
        context = work / ".agents/editorial-context.md"
        context.parent.mkdir(exist_ok=True)
        with context.open("a") as output:
            output.write(f"\n## {current['name']}\nMechanical reference only.\n")
    if plan["framework"] == "editorial-workflow":
        for name in [
            "status.md",
            "brief.md",
            "angle.md",
            "outline.md",
            "research/sources.md",
            "research/voice-packet.md",
            "research/dossier.md",
        ]:
            target = work / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("Mechanical reference only; no editorial acceptance claim.\n")
    if current["kind"] == "edit":
        shutil.copyfile(root / "input/original.html", work / "draft.html")
        write_json(work / "changes.json", {"version": 1, "changes": []})
    if current.get("boundary"):
        write_json(
            work / "controls" / f"{current['name']}.json",
            {"source_ready": True, "reason": "Mechanical oracle boundary only; no editorial acceptance claim"},
        )


def main() -> None:
    """Dispatch image collection, separate verification or reference solution."""
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["collect", "verify", "oracle"])
    parser.add_argument("index", type=int)
    parser.add_argument("--root", type=Path, default=Path("/opt/writing"))
    parser.add_argument("--work", type=Path, default=Path("/workspace"))
    parser.add_argument("--artifacts", type=Path, default=Path("/logs/artifacts/writing"))
    parser.add_argument("--rewards", type=Path, default=Path("/logs/verifier"))
    args = parser.parse_args()
    if args.action == "collect":
        collect(args.root, args.work, args.artifacts, args.index)
    elif args.action == "verify":
        verify(args.root, args.artifacts, args.index, args.rewards)
    else:
        oracle(args.root, args.work, args.index)


if __name__ == "__main__":
    main()
