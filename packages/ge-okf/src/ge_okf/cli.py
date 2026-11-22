"""Typer CLI interface for ge-okf."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from ge_okf import attestations
from ge_okf.attestations import (
    CONFIRMING,
    DEPENDENCY_PREFIX,
    AttestationRecord,
    attestation_path,
    render_record,
)
from ge_okf.external_roots import normalise_external_roots
from ge_okf.freshness import check_freshness
from ge_okf.freshness_diff import compare_freshness
from ge_okf.graph import (
    GRAPH_EXPORTS,
    KnowledgeGraphBuilder,
    _write_output,
    build_knowledge_graph,
    export_all,
    export_graph_report,
    graph_export_formats,
)
from ge_okf.impact import ImpactConfigurationError, check_impact
from ge_okf.parser import OKFParser
from ge_okf.surface import (
    draw_surface,
    load_surface_map,
)
from ge_okf.validator import (
    ValidationProfile,
    find_repo_root,
    validate_directory,
    validate_file,
)

app = typer.Typer(
    name="ge-okf",
    help=(
        "Open Knowledge Format (OKF v0.2) & Graphify Tooling.\n\n"
        "Validate YAML frontmatter schemas, extract structural knowledge graphs, "
        "and verify deterministic concept freshness."
    ),
    no_args_is_help=True,
    add_completion=False,
)

console = Console(stderr=False)
err_console = Console(stderr=True)

_GRAPH_FORMAT_HELP = (
    f"Export format: {', '.join(graph_export_formats())}; 'all' writes "
    f"{', '.join(export.key for export in GRAPH_EXPORTS if export.in_all)}."
)


@app.command("impact")
def impact_cmd(
    path: Annotated[
        Path,
        typer.Argument(help="Path to the OKF knowledge base root directory."),
    ] = Path("okf"),
    base: Annotated[
        str,
        typer.Option("--base", help="Git revision to compare with the working tree."),
    ] = "HEAD^",
    workspace_root: Annotated[
        Path,
        typer.Option(
            "--workspace-root",
            help="Repository root containing the OKF directory and governed sources.",
        ),
    ] = Path("."),
    policy: Annotated[
        Path | None,
        typer.Option(help="Repository policy requiring critical source coverage."),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit the impact report as JSON."),
    ] = False,
) -> None:
    """Require changed governed sources to update a covering OKF concept."""
    try:
        report = check_impact(
            path, base=base, workspace_root=workspace_root, policy=policy
        )
    except ImpactConfigurationError as exc:
        err_console.print(f"[bold red]error:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    if as_json:
        typer.echo(json.dumps(asdict(report), indent=2))
    else:
        console.print("\n[bold cyan]OKF Impact Check[/bold cyan]")
        console.print(f"Base: [bold]{base}[/bold]")
        console.print(f"Changed paths: {len(report.changed_paths)}")
        console.print(f"Unmapped paths: {len(report.unmapped_paths)}")
        for source in report.unmapped_paths:
            disposition = (
                "requires OKF coverage"
                if source in report.required_unmapped_paths
                else "excluded"
                if source in report.excluded_paths
                else "advisory"
            )
            console.print(f"{source}: {disposition}", markup=False)
        for item in report.missing_updates:
            concepts = ", ".join(item.concept_paths)
            console.print(f"[red]{item.source_path}[/red] requires: {concepts}")
        if report.is_current:
            console.print("[bold green]PASSED[/bold green]")
        else:
            console.print("[bold red]FAILED[/bold red]")

    if not report.is_current:
        raise typer.Exit(code=1)


@app.command("validate")
def validate_cmd(
    path: Annotated[
        Path,
        typer.Argument(
            help="Directory containing OKF concepts or path to a Markdown file."
        ),
    ] = Path("okf"),
    profile: Annotated[
        ValidationProfile,
        typer.Option(
            "--profile",
            help="Validation contract: Google OKF conformance or GE graph quality.",
        ),
    ] = ValidationProfile.GE_GRAPH,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict/--no-strict",
            help="Fail on warnings (e.g. missing anchors, orphans).",
        ),
    ] = True,
    check_sources: Annotated[
        bool,
        typer.Option(
            "--check-sources/--no-check-sources",
            help="Verify that files referenced in 'sources' exist on disk.",
        ),
    ] = True,
    check_anchors: Annotated[
        bool,
        typer.Option(
            "--check-anchors/--no-check-anchors",
            help="Verify heading anchors (#anchor) in target markdown files.",
        ),
    ] = True,
    external_root: Annotated[
        list[Path] | None,
        typer.Option(
            "--external-root",
            help=(
                "Repository-relative companion root whose references are not "
                "required in this checkout. Repeat for multiple roots."
            ),
        ),
    ] = None,
    check_legacy: Annotated[
        bool,
        typer.Option(
            "--check-legacy/--no-check-legacy",
            help="Validate deprecation redirection notices in legacy dirs.",
        ),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit JSON ValidationReport on stdout.",
        ),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Show detailed per-file output.",
        ),
    ] = False,
) -> None:
    """Validate OKF YAML frontmatter schemas and cross-reference links."""
    target = path.resolve()
    if not target.exists():
        err_console.print(
            f"[bold red]error:[/bold red] target path '{path}' does not exist."
        )
        raise typer.Exit(code=2)

    legacy_dirs: list[str | Path] | None = ["docs", ".notes"] if check_legacy else None
    try:
        validated_external_roots = normalise_external_roots(external_root)
    except ValueError as exc:
        err_console.print(f"[bold red]error:[/bold red] invalid --external-root: {exc}")
        raise typer.Exit(code=2) from exc

    if target.is_file():
        report = validate_file(
            target,
            strict=strict,
            check_sources=check_sources,
            check_anchors=check_anchors,
            external_roots=validated_external_roots,
            profile=profile,
        )
    else:
        report = validate_directory(
            target,
            strict=strict,
            check_sources=check_sources,
            check_anchors=check_anchors,
            external_roots=validated_external_roots,
            legacy_dirs=legacy_dirs,
            profile=profile,
        )
    fail_on_warnings = strict and profile == ValidationProfile.GE_GRAPH

    if as_json:
        typer.echo(report.model_dump_json(indent=2))
        if not report.is_valid or (fail_on_warnings and report.warning_count > 0):
            raise typer.Exit(code=1)
        return

    # Rich Output
    console.print()
    console.print(
        Panel(
            "[bold cyan]OKF v0.2 Knowledge Base Validation[/bold cyan]",
            expand=False,
        )
    )
    console.print(f"Target: [bold]{path}[/bold] ({report.file_count} files scanned)\n")
    console.print(f"Profile: [bold]{profile.value}[/bold]\n")

    if report.errors or (verbose and report.warnings):
        table = Table(
            title="Validation Findings",
            show_header=True,
            header_style="bold magenta",
        )
        table.add_column("Severity", width=10)
        table.add_column("Rule ID", width=10)
        table.add_column("File", style="cyan")
        table.add_column("Line", justify="right", width=6)
        table.add_column("Message", style="white")

        for err in report.errors:
            table.add_row(
                "[bold red]ERROR[/bold red]",
                err.rule_id,
                err.file_path,
                str(err.line_number or "-"),
                err.message,
            )

        for warn in report.warnings:
            table.add_row(
                "[bold yellow]WARN[/bold yellow]",
                warn.rule_id,
                warn.file_path,
                str(warn.line_number or "-"),
                warn.message,
            )

        console.print(table)
        console.print()

    summary_color = (
        "green"
        if report.is_valid and (not fail_on_warnings or report.warning_count == 0)
        else "red"
    )
    err_color = "bold red" if report.error_count else "bold green"
    warn_color = "bold yellow" if report.warning_count else "bold green"
    summary_text = (
        f"Files Scanned: [bold]{report.file_count}[/bold] | "
        f"Errors: [{err_color}]{report.error_count}[/{err_color}] | "
        f"Warnings: [{warn_color}]{report.warning_count}[/{warn_color}]"
    )
    verdict = (
        "[bold green]PASSED[/bold green]"
        if report.is_valid and (not fail_on_warnings or report.warning_count == 0)
        else "[bold red]FAILED[/bold red]"
    )
    console.print(
        Panel(
            f"{summary_text}\n\nVerdict: {verdict}",
            border_style=summary_color,
            expand=False,
        )
    )

    if not report.is_valid or (fail_on_warnings and report.warning_count > 0):
        raise typer.Exit(code=1)


@app.command("attest")
def attest_cmd(
    notes: Annotated[
        list[Path],
        typer.Argument(help="Notes the record names, as paths to the files."),
    ],
    by: Annotated[
        str, typer.Option("--by", help="Who attests, e.g. claude/my-branch.")
    ],
    method: Annotated[
        str,
        typer.Option("--method", help="What was read or searched, and what was not."),
    ],
    dependency_only: Annotated[
        bool,
        typer.Option("--dependency-only", help="The note was named, not re-read."),
    ] = False,
    status: Annotated[
        str,
        typer.Option(
            help="Reread verdict; unknown retracts the reread named by --retract-at."
        ),
    ] = "pass",
    retract_at: Annotated[
        str | None,
        typer.Option(
            "--retract-at", help="Exact ISO date or time of the reread to retract."
        ),
    ] = None,
    details: Annotated[str | None, typer.Option(help="What changed.")] = None,
    name: Annotated[
        str | None, typer.Option(help="The PR's file name; default: the branch.")
    ] = None,
    path: Annotated[Path, typer.Option("--okf", help="The OKF root.")] = Path("okf"),
) -> None:
    """Record or retract a stamp in this PR's own attestation file.
    Never write stamps in the note."""
    root = path.resolve()
    workspace = find_repo_root(root)
    by = by.strip()
    if not by:
        err_console.print("[bold red]error:[/bold red] --by names no one.")
        raise typer.Exit(code=2)
    if name is None:
        branch = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        name = branch.stdout.strip() if branch.returncode == 0 else ""
    if not name or name == "HEAD":
        err_console.print("[bold red]error:[/bold red] name the file with --name.")
        raise typer.Exit(code=2)
    if not dependency_only and status not in attestations.REREAD_STATUSES:
        err_console.print(
            "[bold red]error:[/bold red] --status is not allowed for a reread."
        )
        raise typer.Exit(code=2)
    if dependency_only and retract_at is not None:
        err_console.print(
            "[bold red]error:[/bold red] --retract-at cannot be used "
            "with --dependency-only."
        )
        raise typer.Exit(code=2)
    if not dependency_only and status == "unknown" and retract_at is None:
        err_console.print(
            "[bold red]error:[/bold red] --status unknown requires --retract-at."
        )
        raise typer.Exit(code=2)
    if status != "unknown" and retract_at is not None:
        err_console.print(
            "[bold red]error:[/bold red] --retract-at requires --status unknown."
        )
        raise typer.Exit(code=2)
    retract_time = None
    if retract_at is not None:
        retract_time = attestations.parse_timestamp(retract_at)
        if retract_time is None:
            err_console.print(
                "[bold red]error:[/bold red] --retract-at needs an ISO date or time."
            )
            raise typer.Exit(code=2)
        retract_time = retract_time.astimezone(UTC)
    kind = "dependency-only" if dependency_only else "reread"
    verdict = "unknown" if dependency_only else status
    method = method.strip()
    text = method
    if dependency_only and not method.startswith(DEPENDENCY_PREFIX):
        text = f"{DEPENDENCY_PREFIX} {method}"
    if not dependency_only and method.startswith(DEPENDENCY_PREFIX):
        err_console.print(
            f"[bold red]error:[/bold red] a re-read method does not start "
            f"{DEPENDENCY_PREFIX!r}; use --dependency-only."
        )
        raise typer.Exit(code=2)
    if not method.removeprefix(DEPENDENCY_PREFIX).strip():
        err_console.print("[bold red]error:[/bold red] --method says nothing.")
        raise typer.Exit(code=2)
    target = attestation_path(root, name)
    folder = target.parent
    if folder.is_symlink() or target.is_symlink() or folder.resolve().parent != root:
        err_console.print(
            f"[bold red]error:[/bold red] {target} or its folder is a symlink."
        )
        raise typer.Exit(code=2)
    parsed = {
        document.relative_path
        for document in OKFParser(workspace).parse_directory(
            root, include_index_documents=True
        )
    }
    lines = []
    note_names = []
    for note in notes:
        if (
            not note.resolve().is_file()
            or root not in note.resolve().parents
            or note.resolve().relative_to(workspace).as_posix() not in parsed
        ):
            err_console.print(
                f"[bold red]error:[/bold red] {note} is not a note in {path}."
            )
            raise typer.Exit(code=2)
        note_name = note.resolve().relative_to(workspace).as_posix()
        note_names.append(note_name)
        if retract_time is None:
            record = AttestationRecord(
                note=note_name,
                by=by,
                at=datetime.now(UTC),
                kind=kind,
                status=verdict,
                method=text,
                details=details,
                source_file="",
            )
            lines.append(render_record(record))
    if retract_time is not None:
        if not target.is_file():
            err_console.print(
                "[bold red]error:[/bold red] no prior reread file to retract from."
            )
            raise typer.Exit(code=2)
        held = target.read_text(encoding="utf-8")
        source = target.relative_to(root.parent).as_posix()
        records, problems = attestations.parse_records(held, source)
        if problems:
            err_console.print(
                "[bold red]error:[/bold red] cannot retract from invalid file "
                f"{source}."
            )
            raise typer.Exit(code=2)
        document = yaml.compose(held)
        canonical_source = held
        canonical_format = False
        if isinstance(document, SequenceNode) and len(document.value) == len(records):
            canonical_format = True
            for entry, record in reversed(
                list(zip(document.value, records, strict=True))
            ):
                at_nodes = (
                    [
                        value
                        for key, value in entry.value
                        if isinstance(key, ScalarNode) and key.value == "at"
                    ]
                    if isinstance(entry, MappingNode)
                    else []
                )
                at_node = at_nodes[0] if len(at_nodes) == 1 else None
                if not isinstance(at_node, ScalarNode) or not (
                    entry.start_mark.index
                    <= at_node.start_mark.index
                    < at_node.end_mark.index
                    <= entry.end_mark.index
                ):
                    canonical_format = False
                    break
                raw_at = held[at_node.start_mark.index : at_node.end_mark.index]
                simple_at = (at_node.style is None and raw_at == at_node.value) or (
                    at_node.style in ('"', "'")
                    and at_node.start_mark.line == at_node.end_mark.line
                    and raw_at.startswith(at_node.style)
                    and raw_at.endswith(at_node.style)
                )
                if not simple_at:
                    canonical_format = False
                    break
                rendered_at = json.dumps(attestations.format_timestamp(record.at))
                canonical_source = (
                    canonical_source[: at_node.start_mark.index]
                    + rendered_at
                    + canonical_source[at_node.end_mark.index :]
                )
        if not canonical_format or canonical_source != "".join(
            render_record(record) for record in records
        ):
            err_console.print(
                "[bold red]error:[/bold red] cannot safely retract from "
                f"non-canonical attestation file {source}."
            )
            raise typer.Exit(code=2)
        updated = list(records)
        for note_name in dict.fromkeys(note_names):
            matches = [
                index
                for index, record in enumerate(records)
                if record.note == note_name
                and record.by == by
                and record.at == retract_time
                and record.kind == "reread"
            ]
            if len(matches) != 1 or records[matches[0]].status not in CONFIRMING:
                err_console.print(
                    f"[bold red]error:[/bold red] no unique confirming reread for "
                    f"{note_name} at {retract_at}."
                )
                raise typer.Exit(code=2)
            index = matches[0]
            record = records[index]
            reason = f"Retraction: {method}"
            if details and details.strip():
                reason = f"{reason}\n{details.strip()}"
            updated[index] = replace(
                record,
                status="unknown",
                details="\n".join(part for part in (record.details, reason) if part),
            )
        _write_output(target, "".join(render_record(record) for record in updated))
        console.print(f"Retracted {len(set(note_names))} reread record(s) in {source}")
        return
    folder.mkdir(parents=True, exist_ok=True)
    held = target.read_text(encoding="utf-8") if target.exists() else ""
    separator = "" if not held or held.endswith("\n") else "\n"
    _write_output(target, held + separator + "".join(lines))
    console.print(
        f"Recorded {len(lines)} {kind} record(s) in {target.relative_to(root.parent)}"
    )


@app.command("graph")
def graph_cmd(
    path: Annotated[
        Path,
        typer.Argument(
            help="Path to OKF knowledge base root directory.",
        ),
    ] = Path("okf"),
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir",
            "-o",
            help="Directory to write graph artifacts.",
        ),
    ] = Path("okf"),
    format: Annotated[
        str,
        typer.Option(
            "--format",
            "-f",
            help=_GRAPH_FORMAT_HELP,
        ),
    ] = "all",
    name: Annotated[
        str,
        typer.Option(
            "--name",
            help="Graph name metadata.",
        ),
    ] = "general-environments-okf-graph",
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit graph metrics as JSON on stdout.",
        ),
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            "-q",
            help="Suppress summary table output.",
        ),
    ] = False,
) -> None:
    """Extract structural Graphify knowledge graph and export artifacts."""
    if format.lower() not in graph_export_formats():
        err_console.print(
            f"[bold red]error:[/bold red] unsupported graph format '{format}'."
        )
        raise typer.Exit(code=2)

    target = path.resolve()
    if not target.is_dir():
        err_console.print(
            f"[bold red]error:[/bold red] directory '{path}' does not exist."
        )
        raise typer.Exit(code=2)

    try:
        kg = build_knowledge_graph(target, graph_name=name, code_layer=True)
    except Exception as exc:
        err_console.print(
            f"[bold red]error:[/bold red] failed to extract knowledge graph: {exc}"
        )
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(kg.summary_dict(), indent=2))
        return

    try:
        written_files = export_all(kg, output_dir, format=format)
    except Exception as exc:
        err_console.print(
            f"[bold red]error:[/bold red] failed to export knowledge graph: {exc}"
        )
        raise typer.Exit(code=1) from exc

    if not quiet:
        console.print()
        console.print(
            Panel(
                "[bold cyan]Graphify Knowledge Graph Extractor[/bold cyan]",
                expand=False,
            )
        )
        cnt_nodes = len(kg.nodes)
        cnt_edges = len(kg.edges)
        console.print(
            f"Extracted [bold green]{cnt_nodes}[/bold green] nodes "
            f"and [bold green]{cnt_edges}[/bold green] edges.\n"
        )

        table = Table(
            title="Knowledge Nodes by Domain",
            show_header=True,
            header_style="bold magenta",
        )
        table.add_column("Domain", style="cyan")
        table.add_column("Nodes", justify="right")
        table.add_column("Edge Count", justify="right")

        for domain, count in sorted(kg.domain_breakdown().items()):
            table.add_row(domain, str(count), str(kg.domain_edge_count(domain)))
        console.print(table)
        console.print()

        file_table = Table(
            title="Generated Graph Artifacts",
            show_header=True,
            header_style="bold green",
        )
        file_table.add_column("Artifact", style="bold white")
        file_table.add_column("Path", style="cyan")
        file_table.add_column("Size (Bytes)", justify="right")

        for fmt, fpath in written_files.items():
            file_table.add_row(
                fmt.upper(),
                str(fpath),
                str(fpath.stat().st_size if fpath.exists() else "-"),
            )
        console.print(file_table)
        console.print()


@app.command("surface")
def surface_cmd(
    base: Annotated[str, typer.Argument(help="Commit to compare the checkout with.")],
    output: Annotated[
        Path,
        typer.Option("--output", "-o", help="Graph page to write."),
    ] = Path("okf/surface.html"),
) -> None:
    """Draw what a change touched, the tests it chose and those left out."""
    root = find_repo_root(Path.cwd())
    module = load_surface_map(root)
    if module is None:
        err_console.print("[bold red]error:[/bold red] no scripts/surface_map.py here.")
        raise typer.Exit(code=2)
    try:
        start, paths, moved = module.changed_since(root, base)
    except subprocess.CalledProcessError as exc:
        err_console.print(f"[bold red]error:[/bold red] {exc.stderr.strip()}")
        raise typer.Exit(code=2) from exc
    picked = module.pick(root, start, paths, moved)
    builder = KnowledgeGraphBuilder(workspace_root=root, name=f"surface of {base}")
    draw_surface(builder, module, picked)
    builder.export_html(output, hidden_domains=[])
    typer.echo(module.explain(picked))
    typer.echo(f"graph: {output}")


@app.command("freshness")
def freshness_cmd(
    path: Annotated[
        Path,
        typer.Argument(
            help="Path to OKF knowledge base root directory.",
        ),
    ] = Path("okf"),
    as_of: Annotated[
        str | None,
        typer.Option(
            "--as-of",
            help="Deterministic ISO 8601 evaluation timestamp.",
        ),
    ] = None,
    base: Annotated[
        str | None,
        typer.Option(
            help="Fail on new merge-base findings; existing errors still fail."
        ),
    ] = None,
    summary_file: Annotated[
        Path | None,
        typer.Option(
            help="Append comparison Markdown to a CI summary file (requires --base)."
        ),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict/--no-strict",
            help=(
                "Fail on passed stale_after dates, impending expirations (<14d) "
                "or source code drift."
            ),
        ),
    ] = True,
    check_git: Annotated[
        bool,
        typer.Option(
            "--check-git/--no-check-git",
            help="Compare committed source timestamps against concept timestamps.",
        ),
    ] = True,
    external_root: Annotated[
        list[Path] | None,
        typer.Option(
            "--external-root",
            help=(
                "Repository-relative companion root whose references are not "
                "required in this checkout. Repeat for multiple roots."
            ),
        ),
    ] = None,
    warn_days: Annotated[
        int,
        typer.Option(
            "--warn-days",
            help="Days threshold for expiring soon warning.",
        ),
    ] = 14,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit FreshnessReport JSON on stdout.",
        ),
    ] = False,
) -> None:
    """Verify concept freshness, expiration dates, and source code drift."""
    target = path.resolve()
    if not target.is_dir():
        err_console.print(
            f"[bold red]error:[/bold red] directory '{path}' does not exist."
        )
        raise typer.Exit(code=2)

    eval_dt = None
    if as_of:
        try:
            eval_dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            if eval_dt.tzinfo is None:
                eval_dt = eval_dt.replace(tzinfo=UTC)
        except ValueError as exc:
            err_console.print(
                f"[bold red]error:[/bold red] invalid ISO timestamp for --as-of: {exc}"
            )
            raise typer.Exit(code=2) from exc

    try:
        validated_external_roots = normalise_external_roots(external_root)
    except ValueError as exc:
        err_console.print(f"[bold red]error:[/bold red] invalid --external-root: {exc}")
        raise typer.Exit(code=2) from exc

    if summary_file is not None and base is None:
        err_console.print("--summary-file requires --base")
        raise typer.Exit(code=2)
    if base is not None:
        try:
            comparison = compare_freshness(
                target,
                base=base,
                strict=strict,
                as_of=eval_dt,
                check_git=check_git,
                warn_days=warn_days,
                external_roots=validated_external_roots,
            )
            if summary_file is not None:
                with summary_file.open("a", encoding="utf-8") as output:
                    output.write(comparison.markdown())
        except (ValueError, OSError) as exc:
            err_console.print(f"error: {exc}", markup=False)
            raise typer.Exit(code=2) from exc
        typer.echo(
            json.dumps(comparison.as_json_dict(), indent=2)
            if as_json
            else comparison.markdown()
        )
        if not comparison.is_current:
            raise typer.Exit(code=1)
        return

    report = check_freshness(
        target,
        as_of=eval_dt,
        check_git=check_git,
        warn_days=warn_days,
        strict=strict,
        external_roots=validated_external_roots,
    )

    if as_json:
        typer.echo(report.model_dump_json(indent=2))
        if not report.is_fresh:
            raise typer.Exit(code=1)
        return

    console.print()
    console.print(
        Panel(
            "[bold cyan]OKF Concept Freshness & Staleness Audit[/bold cyan]",
            expand=False,
        )
    )
    ts_iso = report.evaluated_at.isoformat()
    console.print(
        f"Evaluated [bold]{report.total_concepts_evaluated}[/bold] concepts "
        f"as of [cyan]{ts_iso}[/cyan]\n"
    )

    table = Table(
        title="Concept Freshness Status",
        show_header=True,
        header_style="bold magenta",
    )
    table.add_column("Status", width=14)
    table.add_column("Concept", style="cyan")
    table.add_column("Stale After", width=12)
    table.add_column("Days Left", justify="right", width=10)
    table.add_column("Details", style="white")

    for item in report.items:
        if item.status == "FRESH":
            status_str = "[bold green]FRESH[/bold green]"
        elif item.status == "EXPIRING_SOON":
            status_str = "[bold yellow]EXPIRING[/bold yellow]"
        elif item.status == "STALE":
            status_str = "[bold red]STALE[/bold red]"
        else:
            status_str = f"[dim]{item.status}[/dim]"

        stale_date_str = "-"
        if item.stale_after:
            if isinstance(item.stale_after, datetime):
                stale_date_str = item.stale_after.strftime("%Y-%m-%d")
            else:
                stale_date_str = str(item.stale_after)[:10]

        table.add_row(
            status_str,
            item.file_path,
            stale_date_str,
            str(item.days_remaining) if item.days_remaining is not None else "-",
            item.notes or "",
        )

    console.print(table)
    console.print()

    passing_stale = report.is_fresh and bool(report.stale_count)
    summary_color = "yellow" if passing_stale else "green" if report.is_fresh else "red"
    stale_color = "bold red" if report.stale_count else "bold green"
    exp_color = "bold yellow" if report.expiring_soon_count else "bold green"
    drift_color = "bold yellow" if report.drift_count else "bold green"
    summary_text = (
        f"Fresh: [bold green]{report.fresh_count}[/bold green] | "
        f"Expired: [{stale_color}]{report.stale_count}[/{stale_color}] | "
        f"Expiring Soon: [{exp_color}]{report.expiring_soon_count}[/{exp_color}] | "
        f"Drifted: [{drift_color}]{report.drift_count}[/{drift_color}]"
    )
    # A passed date does not fail a non-strict run, and is never reported as fresh.
    if passing_stale:
        verdict = "[bold yellow]PASSING WITH STALE CONCEPTS[/bold yellow]"
    elif report.is_fresh:
        verdict = "[bold green]ALL CONCEPTS FRESH[/bold green]"
    else:
        verdict = "[bold red]STALENESS DETECTED[/bold red]"
    console.print(
        Panel(
            f"{summary_text}\n\nVerdict: {verdict}",
            border_style=summary_color,
            expand=False,
        )
    )

    if not report.is_fresh:
        raise typer.Exit(code=1)


@app.command("report")
def report_cmd(
    path: Annotated[
        Path,
        typer.Argument(
            help="Path to OKF knowledge base root directory.",
        ),
    ] = Path("okf"),
    output: Annotated[
        Path,
        typer.Option(
            "--output",
            "-o",
            help="Path where GRAPH_REPORT.md will be written.",
        ),
    ] = Path("okf/GRAPH_REPORT.md"),
) -> None:
    """Generate Markdown summary report from knowledge graph."""
    target = path.resolve()
    if not target.is_dir():
        err_console.print(
            f"[bold red]error:[/bold red] directory '{path}' does not exist."
        )
        raise typer.Exit(code=2)

    kg = build_knowledge_graph(target)
    out_file = output.resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    export_graph_report(kg, out_file)
    console.print(
        f"[bold green]Wrote knowledge graph report to {out_file}[/bold green]"
    )


if __name__ == "__main__":
    app()
