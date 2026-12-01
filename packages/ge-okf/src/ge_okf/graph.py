"""Graphify-compatible structural knowledge graph engine and multi-format exporters."""

from __future__ import annotations

import json
import os
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, date, datetime
from importlib.resources import files
from itertools import chain
from pathlib import Path
from typing import Any, NamedTuple

from ge_okf.attestations import CONFIRMING, AttestationRecord, load_attestations
from ge_okf.models import (
    RETIRED_STATUSES,
    ConfidenceLevel,
    GraphEdge,
    GraphNode,
    KnowledgeGraph,
    KnowledgeGraphMetadata,
    NodeType,
    OKFDocument,
    RelationType,
    TrustTier,
)
from ge_okf.parser import OKFParser
from ge_okf.surface import add_code_layer
from ge_okf.validator import find_repo_root

# Node types parsed from the bundle's own notes; the rest are referenced targets.
_NOTE_NODE_TYPES = (NodeType.OKF_CONCEPT, NodeType.OKF_INDEX)
_HTML_DATA_MARKER = "__OKF_GRAPH_RECORDS__\n"


def _as_utc(value: datetime | date) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.combine(value, datetime.min.time(), tzinfo=UTC)


def _write_output(path: Path, content: str | Iterable[str]) -> None:
    # Renaming a fresh file over the path replaces a planted symlink, never follows it.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if isinstance(content, str):
                f.write(content)
            else:
                for chunk in content:
                    f.write(chunk)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _html_safe(text: str) -> str:
    """Escape JSON text so nothing in it can end the page's data block."""
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _claims_a_check(record: Any) -> bool:
    """Whether a `verified` record says a check passed: `unknown` (a dependency-only
    entry) and `fail` confirm nothing."""
    status = (
        record.get("status", "pass")
        if isinstance(record, dict)
        else getattr(record, "status", "pass")
    )
    return status in ("pass", "warning")


class KnowledgeGraphBuilder:
    """Constructs, queries, and exports Graphify structural knowledge graphs."""

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        okf_root: str | Path = "okf",
        name: str = "general-environments-okf-graph",
        version: str = "0.2.0",
        code_layer: bool = False,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        self.code_layer = code_layer
        self.okf_root_param = okf_root
        self.name = name
        self.version = version

        self._nodes: dict[str, GraphNode] = {}
        self._edges: list[GraphEdge] = []
        self._edge_keys: set[tuple[str, str, str]] = set()
        self._extracted_at: datetime | None = None
        self._attested: dict[str, list[AttestationRecord]] = {}

        # Adjacency indices
        self._out_adj: dict[str, list[GraphEdge]] = {}
        self._in_adj: dict[str, list[GraphEdge]] = {}

    def _ensure_workspace_root(self, target_dir: Path) -> Path:
        if self.workspace_root is None:
            self.workspace_root = find_repo_root(target_dir)
        return self.workspace_root

    def build_from_directory(
        self, target_dir: str | Path | None = None
    ) -> KnowledgeGraph:
        """Scan directory, parse all OKF files, and construct the full graph."""
        t_path = (
            Path(target_dir).resolve()
            if target_dir
            else Path(self.okf_root_param).resolve()
        )
        self.okf_root_param = t_path
        ws_root = self._ensure_workspace_root(t_path)
        parser = OKFParser(workspace_root=ws_root)
        documents = parser.parse_directory(
            t_path,
            exclude_names={
                "GRAPH_REPORT.md",
                "FRESHNESS_REPORT.md",
                "VALIDATION_REPORT.md",
            },
            include_index_documents=True,
        )
        self._attested = {}
        for record in load_attestations(t_path)[0]:
            self._attested.setdefault(record.note, []).append(record)
        try:
            return self.build_from_documents(documents)
        finally:
            self._attested = {}

    def build_from_documents(
        self, documents: list[OKFDocument] | tuple[OKFDocument, ...]
    ) -> KnowledgeGraph:
        """Construct knowledge graph from pre-parsed OKF documents."""
        extracted_at = datetime.now(UTC)
        self._extracted_at = extracted_at
        self._nodes.clear()
        self._edges.clear()
        self._edge_keys.clear()
        self._out_adj.clear()
        self._in_adj.clear()

        doc_list = list(documents)
        if doc_list and self.workspace_root is None:
            self._ensure_workspace_root(doc_list[0].path)
        elif self.workspace_root is None:
            self.workspace_root = Path.cwd().resolve()

        # 1. First Pass: Create all primary concept nodes
        for doc in doc_list:
            node = self._create_node_from_doc(doc, as_of=extracted_at)
            self._add_node(node)

        # 2. Second Pass: Extract domain hierarchy / index containment edges
        self._extract_hierarchy_edges()

        # 3. Third Pass: Extract frontmatter and markdown body edges
        for doc in doc_list:
            self._extract_edges_from_doc(doc)

        if self.code_layer and self.workspace_root is not None:
            add_code_layer(self, self.workspace_root)

        # 4. Fourth Pass: Calculate graph metadata and metrics
        metadata = self._compute_metadata(extracted_at=extracted_at)

        return KnowledgeGraph(
            graph=metadata,
            nodes=list(self._nodes.values()),
            edges=self._edges,
        )

    def _add_node(self, node: GraphNode) -> None:
        if node.id not in self._nodes:
            self._nodes[node.id] = node
            self._out_adj[node.id] = []
            self._in_adj[node.id] = []

    def _add_edge(self, edge: GraphEdge) -> None:
        key = (edge.source, edge.target, edge.relation.value)
        if key in self._edge_keys:
            # Multi-edge deduplication: increment count in existing edge metadata
            for existing in self._out_adj.get(edge.source, []):
                if (
                    existing.target == edge.target
                    and existing.relation == edge.relation
                ):
                    existing.metadata["reference_count"] = (
                        existing.metadata.get("reference_count", 1) + 1
                    )
            return

        self._edge_keys.add(key)
        self._edges.append(edge)

        # Ensure synthetic target node exists if external/unparsed
        if edge.target not in self._nodes:
            synthetic_node = self._create_synthetic_node(edge.target)
            self._add_node(synthetic_node)

        self._out_adj.setdefault(edge.source, []).append(edge)
        self._in_adj.setdefault(edge.target, []).append(edge)

    @staticmethod
    def _clock(
        own: datetime | date | None, attested: list[AttestationRecord]
    ) -> datetime | date | None:
        """A note's drift clock: its timestamp, or its latest attestation if later."""
        latest = max((r.at for r in attested), default=None)
        if latest is not None and (own is None or _as_utc(own) < latest):
            return latest
        return own

    def _create_node_from_doc(self, doc: OKFDocument, *, as_of: datetime) -> GraphNode:
        """Build a note's graph node and trust tier; a retired note is deprecated."""
        fm = doc.frontmatter
        rel_path = self._to_rel_path(doc.path)
        is_index = doc.path.name.lower() in ("index.md", "readme.md")

        domain = self._extract_domain(rel_path)
        file_type = NodeType.OKF_INDEX if is_index else NodeType.OKF_CONCEPT

        attested = self._attested.get(rel_path, [])
        # Determine trust tier
        trust_tier = TrustTier.UNVERIFIED
        if fm.status in RETIRED_STATUSES:
            trust_tier = TrustTier.DEPRECATED
        elif verified_list := [
            *(v for v in (fm.verified or []) if _claims_a_check(v)),
            *(r for r in attested if r.status in CONFIRMING),
        ]:
            has_human = any(
                str(
                    v.by
                    if hasattr(v, "by")
                    else (v.get("by", "") if isinstance(v, dict) else "")
                ).startswith("human:")
                or str(
                    v.method
                    if hasattr(v, "method")
                    else (v.get("method", "") if isinstance(v, dict) else "")
                ).startswith("manual-")
                for v in verified_list
            )
            trust_tier = (
                TrustTier.HUMAN_REVIEWED if has_human else TrustTier.MACHINE_CONFIRMED
            )

        metadata: dict[str, Any] = {
            "sha256": doc.sha256,
            "word_count": len(doc.body.split()),
            "verified_count": len(fm.verified)
            if isinstance(fm.verified, list)
            else (1 if fm.verified else 0),
        }
        if fm.generated:
            metadata["generated"] = (
                fm.generated.model_dump()
                if hasattr(fm.generated, "model_dump")
                else fm.generated
            )
        source_descriptors = []
        for source in fm.sources:
            source_ref = source.resource if hasattr(source, "resource") else str(source)
            if not self._is_followable_source(source_ref, doc):
                source_descriptors.append(
                    source.model_dump(mode="json", exclude_none=True)
                    if hasattr(source, "model_dump")
                    else source_ref
                )
        if source_descriptors:
            metadata["source_descriptors"] = source_descriptors

        return GraphNode(
            id=rel_path,
            label=fm.title or doc.path.stem.replace("-", " ").title(),
            concept_type=fm.type or ("Index" if is_index else "Concept"),
            file_type=file_type,
            domain=domain,
            source_file=rel_path,
            status=fm.status.value if hasattr(fm.status, "value") else str(fm.status),
            tags=fm.tags or [],
            description=fm.description or "",
            resource=fm.resource,
            timestamp=self._clock(
                fm.generated.at if fm.generated and fm.generated.at else fm.timestamp,
                attested,
            ),
            stale_after=fm.stale_after,
            is_stale=(
                as_of > _as_utc(fm.stale_after) if fm.stale_after is not None else False
            ),
            trust_tier=trust_tier,
            metadata=metadata,
        )

    def _create_synthetic_node(self, target_id: str) -> GraphNode:
        """Create synthetic node for targets outside parsed OKF concepts."""
        if target_id.startswith(("http://", "https://")):
            return GraphNode(
                id=target_id,
                label=target_id,
                concept_type="ExternalResource",
                file_type=NodeType.EXTERNAL_URL,
                domain="external",
                source_file=target_id,
                status="external",
                tags=["external-url"],
                description=f"External resource: {target_id}",
            )

        if target_id.startswith(
            ("packages/", "services/", "cli/", "infra/", "scripts/", "web/", "images/")
        ):
            file_type = NodeType.SOURCE_CODE
            concept_type = "SourceCode"
            domain = "codebase"
        elif target_id.startswith(("docs/", ".notes/", ".superpowers/")):
            file_type = NodeType.LEGACY_DOC
            concept_type = "LegacyDoc"
            domain = "legacy"
        else:
            file_type = NodeType.UNRESOLVED_REFERENCE
            concept_type = "UnresolvedReference"
            domain = self._extract_domain(target_id)

        stem = Path(target_id).stem.replace("-", " ").replace("_", " ").title()
        return GraphNode(
            id=target_id,
            label=stem,
            concept_type=concept_type,
            file_type=file_type,
            domain=domain,
            source_file=target_id,
            status="unverified",
            tags=[domain],
            description=f"Referenced target: {target_id}",
        )

    def _extract_domain(self, rel_path: str) -> str:
        parts = Path(rel_path).parts
        if len(parts) > 1 and parts[0] == "okf":
            return parts[1] if len(parts) > 2 else "root"
        if len(parts) > 0:
            if parts[0] in (
                "packages",
                "services",
                "cli",
                "web",
                "infra",
                "scripts",
                "images",
            ):
                return "codebase"
            if parts[0] in ("docs", ".notes"):
                return "legacy"
            return parts[0]
        return "root"

    def _to_rel_path(self, path: str | Path) -> str:
        p = Path(path)
        ws = self.workspace_root or Path.cwd().resolve()
        if p.is_absolute():
            try:
                return p.relative_to(ws).as_posix()
            except ValueError:
                return p.as_posix()
        return p.as_posix()

    def _is_followable_source(self, source_ref: str, source_doc: OKFDocument) -> bool:
        """Return whether a source resource names a path or URL."""
        candidate = source_ref.strip()
        if not candidate:
            return False
        if candidate.startswith(("http://", "https://", "mailto:")):
            return True

        clean_target = candidate.split("#", 1)[0]
        ws = self.workspace_root or Path.cwd().resolve()
        if (ws / clean_target).exists() or (
            source_doc.path.parent / clean_target
        ).exists():
            return True
        if clean_target.startswith(("/", "./", "../")):
            return True
        if "/" in clean_target or "\\" in clean_target:
            return True
        return not any(char.isspace() for char in clean_target) and bool(
            Path(clean_target).suffix
        )

    def _resolve_target_path(self, target_ref: str, source_doc: OKFDocument) -> str:
        if target_ref.startswith(("http://", "https://", "mailto:")):
            return target_ref

        clean_target = target_ref.split("#")[0].strip()
        if not clean_target:
            return source_doc.relative_path

        ws = self.workspace_root or Path.cwd().resolve()

        def graph_path(path: Path, *, preserve_logical_path: bool = False) -> str:
            normalized = (
                Path(os.path.abspath(path)) if preserve_logical_path else path.resolve()
            )
            if normalized.is_dir():
                index = next(
                    (
                        child
                        for child in normalized.iterdir()
                        if child.is_file() and child.name.lower() == "index.md"
                    ),
                    None,
                )
                if index is not None:
                    normalized = index
            return self._to_rel_path(normalized)

        if clean_target.startswith("/"):
            bundle_root = Path(self.okf_root_param)
            if not bundle_root.is_absolute():
                bundle_root = ws / bundle_root
            return graph_path(bundle_root / clean_target.lstrip("/"))
        source_dir = source_doc.path.parent
        if (source_dir / clean_target).exists():
            # Normalize `..` without dereferencing repository symlinks such as
            # `.notes`; graph IDs describe the checkout path, not its target.
            return graph_path(
                source_dir / clean_target,
                preserve_logical_path=True,
            )
        if (ws / clean_target).exists():
            # Prefer a link resolved from its document above. In a managed
            # worktree, resolving ../../packages/... from the workspace root
            # can accidentally escape into the canonical checkout.
            return graph_path(ws / clean_target, preserve_logical_path=True)

        if any(
            clean_target.startswith(prefix)
            for prefix in (
                "okf/",
                "packages/",
                "services/",
                "cli/",
                "docs/",
                ".notes/",
                "web/",
                "infra/",
                "scripts/",
                "images/",
            )
        ):
            return clean_target

        resolved = (source_dir / clean_target).resolve()
        return self._to_rel_path(resolved)

    def _extract_hierarchy_edges(self) -> None:
        """Create containment edges from root INDEX to domain indexes."""
        root_index = "okf/INDEX.md"
        domain_indexes: dict[str, str] = {}

        for node_id, node in self._nodes.items():
            if node.file_type == NodeType.OKF_INDEX:
                if node_id.lower() in ("okf/index.md", "okf/readme.md"):
                    continue
                domain_indexes[node.domain] = node_id
                if root_index in self._nodes:
                    self._add_edge(
                        GraphEdge(
                            source=root_index,
                            target=node_id,
                            relation=RelationType.CONTAINS,
                            confidence=ConfidenceLevel.INFERRED,
                            confidence_score=0.75,
                            provenance="hierarchy:root_containment",
                            weight=0.4,
                        )
                    )

        for node_id, node in self._nodes.items():
            if node.file_type == NodeType.OKF_CONCEPT and node.domain in domain_indexes:
                dom_index_id = domain_indexes[node.domain]
                self._add_edge(
                    GraphEdge(
                        source=dom_index_id,
                        target=node_id,
                        relation=RelationType.CONTAINS,
                        confidence=ConfidenceLevel.INFERRED,
                        confidence_score=0.75,
                        provenance="hierarchy:domain_containment",
                        weight=0.4,
                    )
                )

    def _extract_edges_from_doc(self, doc: OKFDocument) -> None:
        fm = doc.frontmatter
        source_id = self._to_rel_path(doc.path)

        # 1. depends_on
        for dep in fm.depends_on:
            target_id = self._resolve_target_path(dep, doc)
            self._add_edge(
                GraphEdge(
                    source=source_id,
                    target=target_id,
                    relation=RelationType.DEPENDS_ON,
                    confidence=ConfidenceLevel.EXTRACTED,
                    confidence_score=1.0,
                    provenance="frontmatter:depends_on",
                    weight=1.0,
                    metadata={"raw_target": dep},
                )
            )

        # 2. implements
        for imp in fm.implements:
            target_id = self._resolve_target_path(imp, doc)
            self._add_edge(
                GraphEdge(
                    source=source_id,
                    target=target_id,
                    relation=RelationType.IMPLEMENTS,
                    confidence=ConfidenceLevel.EXTRACTED,
                    confidence_score=1.0,
                    provenance="frontmatter:implements",
                    weight=1.0,
                    metadata={"raw_target": imp},
                )
            )

        # 3. supersedes
        for sup in fm.supersedes:
            target_id = self._resolve_target_path(sup, doc)
            self._add_edge(
                GraphEdge(
                    source=source_id,
                    target=target_id,
                    relation=RelationType.SUPERSEDES,
                    confidence=ConfidenceLevel.EXTRACTED,
                    confidence_score=1.0,
                    provenance="frontmatter:supersedes",
                    weight=1.0,
                    metadata={"raw_target": sup},
                )
            )

        # 4. superseded_by
        if fm.superseded_by:
            target_id = self._resolve_target_path(fm.superseded_by, doc)
            self._add_edge(
                GraphEdge(
                    source=target_id,
                    target=source_id,
                    relation=RelationType.SUPERSEDES,
                    confidence=ConfidenceLevel.INFERRED,
                    confidence_score=0.95,
                    provenance="frontmatter:superseded_by_inferred",
                    weight=1.0,
                )
            )

        # 5. sources
        for src in fm.sources:
            source_ref = src.resource if hasattr(src, "resource") else str(src)
            if not self._is_followable_source(source_ref, doc):
                continue
            target_id = self._resolve_target_path(source_ref, doc)
            self._add_edge(
                GraphEdge(
                    source=source_id,
                    target=target_id,
                    relation=RelationType.SOURCES_FROM,
                    confidence=ConfidenceLevel.EXTRACTED,
                    confidence_score=0.90,
                    provenance="frontmatter:sources",
                    weight=0.9,
                    metadata={"raw_target": source_ref},
                )
            )

        # 6. resource
        if fm.resource:
            target_id = self._resolve_target_path(fm.resource, doc)
            self._add_edge(
                GraphEdge(
                    source=source_id,
                    target=target_id,
                    relation=RelationType.IMPLEMENTS_RESOURCE,
                    confidence=ConfidenceLevel.EXTRACTED,
                    confidence_score=0.90,
                    provenance="frontmatter:resource",
                    weight=0.9,
                    metadata={"raw_target": fm.resource},
                )
            )

        # 7. related
        for rel in fm.related:
            target_id = self._resolve_target_path(rel, doc)
            self._add_edge(
                GraphEdge(
                    source=source_id,
                    target=target_id,
                    relation=RelationType.RELATED_TO,
                    confidence=ConfidenceLevel.EXTRACTED,
                    confidence_score=0.85,
                    provenance="frontmatter:related",
                    weight=0.5,
                    metadata={"raw_target": rel},
                )
            )

        # 8. Inline Markdown links
        for link in doc.inline_links:
            target_raw = link.raw_target
            if target_raw.startswith("#"):
                continue
            target_id = self._resolve_target_path(target_raw, doc)
            anchor = target_raw.split("#")[1] if "#" in target_raw else None
            edge_meta: dict[str, Any] = {
                "text": link.text,
                "line_number": link.line,
                "raw_target": target_raw,
            }
            if anchor:
                edge_meta["anchor"] = anchor

            self._add_edge(
                GraphEdge(
                    source=source_id,
                    target=target_id,
                    relation=RelationType.REFERENCES,
                    confidence=ConfidenceLevel.EXTRACTED,
                    confidence_score=0.80,
                    provenance="body:markdown_link",
                    weight=0.6,
                    metadata=edge_meta,
                )
            )

    def _compute_metadata(
        self, *, extracted_at: datetime | None = None
    ) -> KnowledgeGraphMetadata:
        extracted_at = extracted_at or self._extracted_at or datetime.now(UTC)
        node_count = len(self._nodes)
        edge_count = len(self._edges)
        possible_edges = node_count * (node_count - 1) if node_count > 1 else 1
        density = round(edge_count / possible_edges, 6) if node_count > 1 else 0.0

        is_dag, _ = self.check_cycles()
        domains = sorted(
            {node.domain for node in self._nodes.values() if node.domain != "external"}
        )

        root_str = (
            self._to_rel_path(self.workspace_root) if self.workspace_root else "okf"
        )

        return KnowledgeGraphMetadata(
            name=self.name,
            version=self.version,
            extracted_at=extracted_at.isoformat(),
            root_path=root_str,
            node_count=node_count,
            edge_count=edge_count,
            density=density,
            is_dag=is_dag,
            connected_components_count=self._connected_components_count(),
            domains=domains,
        )

    def _connected_components_count(self) -> int:
        """Count weakly connected components across every graph node."""
        unseen = set(self._nodes)
        components = 0
        neighbors: dict[str, set[str]] = {node_id: set() for node_id in unseen}
        for edge in self._edges:
            neighbors.setdefault(edge.source, set()).add(edge.target)
            neighbors.setdefault(edge.target, set()).add(edge.source)

        while unseen:
            components += 1
            pending = [unseen.pop()]
            while pending:
                current = pending.pop()
                connected = neighbors.get(current, set()) & unseen
                unseen.difference_update(connected)
                pending.extend(connected)
        return components

    # --- Graph Analysis Algorithms ---

    def in_degree(self, node_id: str) -> int:
        return len(self._in_adj.get(node_id, []))

    def out_degree(self, node_id: str) -> int:
        return len(self._out_adj.get(node_id, []))

    def total_degree(self, node_id: str) -> int:
        return self.in_degree(node_id) + self.out_degree(node_id)

    def get_hub_nodes(self, top_n: int = 5) -> list[tuple[str, int, int, int]]:
        """Return top hub nodes sorted by (in_degree, total_degree) descending."""
        scored = []
        for nid, node in self._nodes.items():
            if node.file_type in _NOTE_NODE_TYPES:
                in_d = self.in_degree(nid)
                out_d = self.out_degree(nid)
                scored.append((nid, in_d, out_d, in_d + out_d))
        scored.sort(key=lambda x: (x[1], x[3]), reverse=True)
        return scored[:top_n]

    def get_orphan_nodes(self) -> list[str]:
        """Find concepts with 0 in-degree and 0 out-degree (excluding root index)."""
        orphans = []
        for nid, node in self._nodes.items():
            if node.file_type == NodeType.OKF_CONCEPT and self.total_degree(nid) == 0:
                orphans.append(nid)
        return sorted(orphans)

    def check_cycles(self) -> tuple[bool, list[list[str]]]:
        """Detect directed cycles using 3-color DFS. Returns (is_dag, cycles)."""
        visited: dict[str, int] = {
            nid: 0 for nid in self._nodes
        }  # 0=White, 1=Gray, 2=Black
        cycles: list[list[str]] = []

        def dfs(u: str, path: list[str]) -> None:
            visited[u] = 1
            path.append(u)

            for edge in self._out_adj.get(u, []):
                if edge.relation in (
                    RelationType.DEPENDS_ON,
                    RelationType.SUPERSEDES,
                    RelationType.IMPLEMENTS,
                ):
                    v = edge.target
                    if v not in visited:
                        continue
                    if visited[v] == 1:
                        if v in path:
                            idx = path.index(v)
                            cycle_path = path[idx:] + [v]
                            cycles.append(cycle_path)
                    elif visited[v] == 0:
                        dfs(v, path)

            path.pop()
            visited[u] = 2

        for nid in sorted(self._nodes.keys()):
            if visited[nid] == 0:
                dfs(nid, [])

        return (len(cycles) == 0, cycles)

    def get_transitive_dependencies(
        self,
        node_id: str,
        relations: set[RelationType] | None = None,
    ) -> set[str]:
        """Get all downstream concepts transitively depended upon by node_id."""
        rel_filter = relations or {
            RelationType.DEPENDS_ON,
            RelationType.IMPLEMENTS,
        }
        visited: set[str] = set()
        stack = [node_id]

        while stack:
            curr = stack.pop()
            for edge in self._out_adj.get(curr, []):
                if edge.relation in rel_filter and edge.target not in visited:
                    visited.add(edge.target)
                    stack.append(edge.target)

        return visited

    def get_transitive_dependents(
        self,
        node_id: str,
        relations: set[RelationType] | None = None,
    ) -> set[str]:
        """Get all upstream concepts that transitively depend on node_id."""
        rel_filter = relations or {
            RelationType.DEPENDS_ON,
            RelationType.IMPLEMENTS,
        }
        visited: set[str] = set()
        stack = [node_id]

        while stack:
            curr = stack.pop()
            for edge in self._in_adj.get(curr, []):
                if edge.relation in rel_filter and edge.source not in visited:
                    visited.add(edge.source)
                    stack.append(edge.source)

        return visited

    # --- Exporters ---

    def export_json(self, output_path: str | Path) -> str:
        """Export NetworkX-compatible node-link JSON."""
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)

        data = {
            "directed": True,
            "multigraph": False,
            "graph": self._compute_metadata().model_dump(mode="json"),
            "nodes": [n.model_dump(mode="json") for n in self._nodes.values()],
            "links": [e.model_dump(mode="json") for e in self._edges],
        }

        content = json.dumps(data, indent=2)
        _write_output(p, content)
        return content

    def _jsonl_records(self) -> Iterator[dict[str, Any]]:
        """Yield the graph header, then every node and every edge, one record each."""
        yield {
            "type": "graph_header",
            "data": self._compute_metadata().model_dump(mode="json"),
        }
        for node in self._nodes.values():
            yield {"type": "node", "data": node.model_dump(mode="json")}
        for edge in self._edges:
            yield {"type": "edge", "data": edge.model_dump(mode="json")}

    def export_jsonl(self, output_path: str | Path) -> None:
        """Export streaming line-delimited JSONL format."""
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)

        _write_output(
            p, (json.dumps(record) + "\n" for record in self._jsonl_records())
        )

    def _default_hidden_domains(self) -> list[str]:
        """Return the domains holding no OKF note; the viewer starts them hidden."""
        with_notes = {
            node.domain
            for node in self._nodes.values()
            if node.file_type in _NOTE_NODE_TYPES
        }
        return sorted({node.domain for node in self._nodes.values()} - with_notes)

    def export_html(
        self, output_path: str | Path, hidden_domains: list[str] | None = None
    ) -> None:
        """Export a self-contained interactive viewer page that opens from disk."""
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)

        viewer = files("ge_okf").joinpath("graph_viewer.html")
        head, tail = viewer.read_text(encoding="utf-8").split(_HTML_DATA_MARKER)
        view = {
            "type": "view",
            "data": {
                "hidden_domains": (
                    self._default_hidden_domains()
                    if hidden_domains is None
                    else hidden_domains
                )
            },
        }

        def chunks() -> Iterator[str]:
            """Yield the page: viewer head, one escaped record per line, viewer tail."""
            yield head
            for record in chain([view], self._jsonl_records()):
                yield _html_safe(json.dumps(record)) + "\n"
            yield tail

        _write_output(p, chunks())

    def export_graphml(self, output_path: str | Path) -> str:
        """Export GraphML XML format for Gephi/Cytoscape/Neo4j."""
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)

        ns = "http://graphml.graphdrawing.org/xmlns"
        root = ET.Element("graphml", xmlns=ns)
        root.set("xmlns:xsi", "http://www.w3.org/2001/XMLSchema-instance")
        root.set("xsi:schemaLocation", f"{ns} {ns}/1.0/graphml.xsd")

        node_keys = [
            ("d0", "label", "string"),
            ("d1", "concept_type", "string"),
            ("d2", "file_type", "string"),
            ("d3", "domain", "string"),
            ("d4", "status", "string"),
            ("d5", "tags", "string"),
            ("d6", "description", "string"),
            ("d7", "resource", "string"),
            ("d8", "timestamp", "string"),
            ("d9", "stale_after", "string"),
            ("d10", "is_stale", "boolean"),
            ("d11", "trust_tier", "string"),
        ]
        for kid, name, ktype in node_keys:
            k_elem = ET.SubElement(root, "key", id=kid, attr_name=name, attr_type=ktype)
            k_elem.set("for", "node")
            k_elem.attrib["attr.name"] = name
            k_elem.attrib["attr.type"] = ktype
            del k_elem.attrib["attr_name"]
            del k_elem.attrib["attr_type"]

        edge_keys = [
            ("e0", "relation", "string"),
            ("e1", "confidence", "string"),
            ("e2", "confidence_score", "double"),
            ("e3", "provenance", "string"),
            ("e4", "weight", "double"),
        ]
        for kid, name, ktype in edge_keys:
            k_elem = ET.SubElement(root, "key", id=kid, attr_name=name, attr_type=ktype)
            k_elem.set("for", "edge")
            k_elem.attrib["attr.name"] = name
            k_elem.attrib["attr.type"] = ktype
            del k_elem.attrib["attr_name"]
            del k_elem.attrib["attr_type"]

        g_elem = ET.SubElement(root, "graph", id=self.name, edgedefault="directed")

        for node in self._nodes.values():
            n_elem = ET.SubElement(g_elem, "node", id=node.id)
            ts_str = (
                node.timestamp.isoformat()
                if isinstance(node.timestamp, (datetime, date))
                else (str(node.timestamp) if node.timestamp else "")
            )
            stale_str = (
                node.stale_after.isoformat()
                if isinstance(node.stale_after, (datetime, date))
                else (str(node.stale_after) if node.stale_after else "")
            )
            values = {
                "d0": str(node.label),
                "d1": str(node.concept_type),
                "d2": node.file_type.value
                if hasattr(node.file_type, "value")
                else str(node.file_type),
                "d3": str(node.domain),
                "d4": str(node.status),
                "d5": ",".join(node.tags),
                "d6": str(node.description),
                "d7": str(node.resource or ""),
                "d8": ts_str,
                "d9": stale_str,
                "d10": "true" if node.is_stale else "false",
                "d11": node.trust_tier.value
                if hasattr(node.trust_tier, "value")
                else str(node.trust_tier),
            }
            for kid, val in values.items():
                if val:
                    d = ET.SubElement(n_elem, "data", key=kid)
                    d.text = str(val)

        for i, edge in enumerate(self._edges):
            e_elem = ET.SubElement(
                g_elem,
                "edge",
                id=f"e{i}",
                source=edge.source,
                target=edge.target,
            )
            e_values = {
                "e0": edge.relation.value
                if hasattr(edge.relation, "value")
                else str(edge.relation),
                "e1": edge.confidence.value
                if hasattr(edge.confidence, "value")
                else str(edge.confidence),
                "e2": str(edge.confidence_score),
                "e3": edge.provenance or "",
                "e4": str(edge.weight),
            }
            for kid, val in e_values.items():
                d = ET.SubElement(e_elem, "data", key=kid)
                d.text = val

        xml_str = ET.tostring(root, encoding="utf-8", xml_declaration=True).decode(
            "utf-8"
        )
        _write_output(p, xml_str)
        return xml_str

    def export_markdown_report(self, output_path: str | Path) -> str:
        """Export human-readable Markdown summary report (GRAPH_REPORT.md)."""
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)

        meta = self._compute_metadata()
        hub_nodes = self.get_hub_nodes(top_n=5)
        orphans = self.get_orphan_nodes()
        is_dag, cycles = self.check_cycles()

        domain_counts: dict[str, int] = {}
        for node in self._nodes.values():
            domain_counts[node.domain] = domain_counts.get(node.domain, 0) + 1

        rel_counts: dict[str, int] = {}
        for edge in self._edges:
            r_val = (
                edge.relation.value
                if hasattr(edge.relation, "value")
                else str(edge.relation)
            )
            rel_counts[r_val] = rel_counts.get(r_val, 0) + 1

        lines = [
            "# OKF Structural Knowledge Graph Report",
            "",
            f"**Extracted At:** `{meta.extracted_at}`",
            f"**Knowledge Base Root:** `{meta.root_path}`",
            f"**Graph Name:** `{meta.name}` (`v{meta.version}`)",
            "",
            "---",
            "",
            "## 1. Graph Metrics Overview",
            "",
            "| Metric | Value |",
            "| :--- | :--- |",
            f"| **Total Nodes** | {meta.node_count} |",
            f"| **Total Edges** | {meta.edge_count} |",
            f"| **Graph Density** | {meta.density:.6f} |",
            (
                f"| **Directed Acyclic Graph (DAG)** | "
                f"{'✅ Yes' if is_dag else '⚠️ No (Cycles Detected)'} |"
            ),
            (
                f"| **Active Domains** | {len(meta.domains)} "
                f"({', '.join(f'`{d}`' for d in meta.domains)}) |"
            ),
            "",
            "---",
            "",
            "## 2. Concept Domain Distribution",
            "",
            "| Domain | Node Count | Percentage |",
            "| :--- | :---: | :---: |",
        ]

        for dom, cnt in sorted(domain_counts.items(), key=lambda x: x[1], reverse=True):
            pct = (cnt / meta.node_count * 100) if meta.node_count else 0.0
            lines.append(f"| `{dom}` | {cnt} | {pct:.1f}% |")

        lines.extend(
            [
                "",
                "---",
                "",
                "## 3. Edge Relations Breakdown",
                "",
                "| Relation Type | Count | Percentage |",
                "| :--- | :---: | :---: |",
            ]
        )

        for rel, cnt in sorted(rel_counts.items(), key=lambda x: x[1], reverse=True):
            pct = (cnt / meta.edge_count * 100) if meta.edge_count else 0.0
            lines.append(f"| `{rel}` | {cnt} | {pct:.1f}% |")

        lines.extend(
            [
                "",
                "---",
                "",
                "## 4. Top Hub Concepts (Highest Centrality)",
                "",
                "| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |",
                "| :---: | :--- | :--- | :---: | :---: | :---: |",
            ]
        )

        for rank, (nid, in_d, out_d, tot_d) in enumerate(hub_nodes, start=1):
            dom = self._nodes[nid].domain if nid in self._nodes else "unknown"
            lines.append(f"| {rank} | `{nid}` | `{dom}` | {in_d} | {out_d} | {tot_d} |")

        lines.extend(
            [
                "",
                "---",
                "",
                "## 5. Orphan Concepts & Integrity Alerts",
                "",
            ]
        )

        if orphans:
            lines.append(f"⚠️ **Found {len(orphans)} disconnected orphan concepts:**")
            for orph in orphans:
                lines.append(f"- `{orph}`")
        else:
            lines.append(
                "✅ **No orphan concepts found.** All concepts are connected "
                "via structural edges or indices."
            )

        if not is_dag:
            lines.extend(
                [
                    "",
                    f"⚠️ **Detected {len(cycles)} cyclic dependency paths:**",
                ]
            )
            for c in cycles:
                lines.append(f"- {' -> '.join(f'`{node}`' for node in c)}")

        lines.append("")
        content = "\n".join(lines)
        _write_output(p, content)
        return content


class GraphExport(NamedTuple):
    """One `ge-okf graph --format` choice: its names, output file and exporter."""

    key: str
    aliases: tuple[str, ...]
    file_name: str
    write: Callable[[KnowledgeGraphBuilder, Path], object]
    in_all: bool


GRAPH_EXPORTS = (
    GraphExport("json", (), "graph.json", KnowledgeGraphBuilder.export_json, True),
    GraphExport("jsonl", (), "graph.jsonl", KnowledgeGraphBuilder.export_jsonl, True),
    GraphExport(
        "graphml", (), "graph.graphml", KnowledgeGraphBuilder.export_graphml, True
    ),
    GraphExport(
        "report",
        ("md", "markdown"),
        "GRAPH_REPORT.md",
        KnowledgeGraphBuilder.export_markdown_report,
        True,
    ),
    GraphExport("html", (), "graph.html", KnowledgeGraphBuilder.export_html, False),
)


def graph_export_formats() -> list[str]:
    """Return every accepted `--format` value: `all`, then each key and its aliases."""
    return [
        "all",
        *(name for export in GRAPH_EXPORTS for name in (export.key, *export.aliases)),
    ]


def build_knowledge_graph(
    target_path: str | Path = "okf",
    workspace_root: str | Path | None = None,
    graph_name: str = "general-environments-okf-graph",
    code_layer: bool = False,
) -> KnowledgeGraph:
    """Convenience helper to extract structural knowledge graph."""
    t_obj = Path(target_path).resolve()
    ws = Path(workspace_root).resolve() if workspace_root else find_repo_root(t_obj)
    builder = KnowledgeGraphBuilder(
        workspace_root=ws, okf_root=t_obj, name=graph_name, code_layer=code_layer
    )
    return builder.build_from_directory(t_obj)


def export_all(
    kg: KnowledgeGraph,
    output_dir: str | Path,
    format: str = "all",
    workspace_root: str | Path | None = None,
) -> dict[str, Path]:
    """Export knowledge graph to designated formats."""
    if Path(output_dir).is_symlink():
        raise ValueError(
            f"refusing to export into a symlinked output directory: {output_dir}"
        )
    out_p = Path(output_dir).resolve()
    ws = Path(workspace_root).resolve() if workspace_root else find_repo_root(out_p)
    builder = KnowledgeGraphBuilder(workspace_root=ws, name=kg.graph.name)
    builder._extracted_at = datetime.fromisoformat(kg.graph.extracted_at)
    builder._nodes = {n.id: n for n in kg.nodes}
    builder._edges = list(kg.edges)
    for edge in kg.edges:
        builder._out_adj.setdefault(edge.source, []).append(edge)
        builder._in_adj.setdefault(edge.target, []).append(edge)

    out_p.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}

    fmt_lower = format.lower()

    for export in GRAPH_EXPORTS:
        named = fmt_lower in (export.key, *export.aliases)
        if named or (fmt_lower == "all" and export.in_all):
            target = out_p / export.file_name
            export.write(builder, target)
            written[export.key] = target

    return written


def export_graph_report(kg: KnowledgeGraph, output_path: str | Path) -> str:
    """Export standalone markdown report."""
    builder = KnowledgeGraphBuilder(name=kg.graph.name)
    builder._nodes = {n.id: n for n in kg.nodes}
    builder._edges = list(kg.edges)
    for edge in kg.edges:
        builder._out_adj.setdefault(edge.source, []).append(edge)
        builder._in_adj.setdefault(edge.target, []).append(edge)
    return builder.export_markdown_report(output_path)
