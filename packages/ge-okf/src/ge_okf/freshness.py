"""Deterministic freshness, staleness, and source drift verification engine."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path

from ge_okf.external_roots import is_external_reference, normalise_external_roots
from ge_okf.graph import KnowledgeGraphBuilder
from ge_okf.models import (
    RETIRED_STATUSES,
    FreshnessReport,
    GraphNode,
    KnowledgeGraph,
    NodeType,
    RelationType,
    StalenessItem,
    StalenessReason,
)
from ge_okf.validator import find_repo_root


def _as_utc(value: datetime | date) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.combine(value, datetime.min.time(), tzinfo=UTC)


class FreshnessAuditor:
    """Evaluates OKF concepts and graph relations for staleness and drift."""

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        max_verification_age_days: int = 90,
        warn_days: int = 14,
        external_roots: Sequence[str | Path] | None = None,
        history_root: Path | None = None,
        source_revision: str = "HEAD",
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        self.history_root = history_root
        self.source_revision = source_revision
        self.max_verification_age_days = max_verification_age_days
        self.warn_days = warn_days
        self.external_roots = normalise_external_roots(external_roots)

    def _ensure_workspace_root(self, graph: KnowledgeGraph) -> Path:
        if self.workspace_root is None:
            if graph.nodes:
                self.workspace_root = find_repo_root(graph.nodes[0].source_file)
            else:
                self.workspace_root = Path.cwd().resolve()
        return self.workspace_root

    def _source_modified_at(self, source_path: Path) -> datetime | None:
        """Return the committed timestamp, falling back to mtime outside Git."""
        root = self.workspace_root or Path.cwd().resolve()
        history_root = self.history_root or root
        if (history_root / ".git").exists():
            try:
                relative = source_path.relative_to(root).as_posix()
            except ValueError:
                return None
            result = subprocess.run(
                [
                    "git",
                    "log",
                    "-1",
                    "--format=%cI",
                    self.source_revision,
                    "--",
                    relative,
                ],
                cwd=history_root,
                capture_output=True,
                check=False,
                text=True,
            )
            if result.returncode != 0 or not result.stdout.strip():
                return None
            return datetime.fromisoformat(result.stdout.strip())
        return datetime.fromtimestamp(source_path.stat().st_mtime, tz=UTC)

    def audit(
        self,
        graph: KnowledgeGraph,
        as_of: datetime | str | None = None,
        strict: bool = False,
        warn_days: int | None = None,
        check_git: bool = True,
    ) -> FreshnessReport:
        """Run full deterministic freshness audit on knowledge graph."""
        ws_root = self._ensure_workspace_root(graph)
        threshold_days = warn_days if warn_days is not None else self.warn_days

        if as_of is None:
            ref_dt = datetime.now(UTC)
        elif isinstance(as_of, str):
            ref_dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            if ref_dt.tzinfo is None:
                ref_dt = ref_dt.replace(tzinfo=UTC)
        else:
            ref_dt = as_of if as_of.tzinfo else as_of.replace(tzinfo=UTC)

        items: list[StalenessItem] = []
        node_map = {n.id: n for n in graph.nodes}

        hard_stale_ids: set[str] = set()
        drifted_ids: set[str] = set()
        expiring_soon_ids: set[str] = set()

        # 1. Rule FRS-001: Hard Expiration Check & Impending Expiration
        for node in graph.nodes:
            if node.file_type not in (NodeType.OKF_CONCEPT, NodeType.OKF_INDEX):
                continue
            if node.stale_after:
                stale_dt = _as_utc(node.stale_after)
                if ref_dt > stale_dt:
                    days_over = (ref_dt - stale_dt).days
                    hard_stale_ids.add(node.id)
                    node.is_stale = True
                    msg = (
                        f"Concept expired {days_over} days ago "
                        f"(stale_after: {node.stale_after})"
                    )
                    items.append(
                        StalenessItem(
                            rule_id="FRS-001",
                            concept_id=node.id,
                            concept_title=node.label,
                            reason=StalenessReason.HARD_EXPIRED,
                            # A passed date asks for a re-read; it must not block
                            # every push in the repo on the day it passes.
                            severity="WARN",
                            status="STALE",
                            stale_after=stale_dt,
                            days_remaining=-days_over,
                            message=msg,
                            details={
                                "stale_after": node.stale_after,
                                "days_overdue": days_over,
                                "reference_time": ref_dt.isoformat(),
                            },
                        )
                    )
                else:
                    days_left = (stale_dt - ref_dt).days
                    if 0 <= days_left <= threshold_days:
                        expiring_soon_ids.add(node.id)
                        msg = (
                            f"Concept expires in {days_left} days "
                            f"(stale_after: {node.stale_after})"
                        )
                        items.append(
                            StalenessItem(
                                rule_id="FRS-001",
                                concept_id=node.id,
                                concept_title=node.label,
                                reason=StalenessReason.EXPIRING_SOON,
                                severity="WARN",
                                status="EXPIRING_SOON",
                                stale_after=stale_dt,
                                days_remaining=days_left,
                                message=msg,
                                details={
                                    "stale_after": node.stale_after,
                                    "days_remaining": days_left,
                                    "reference_time": ref_dt.isoformat(),
                                },
                            )
                        )
                    else:
                        items.append(
                            StalenessItem(
                                rule_id="FRS-001",
                                concept_id=node.id,
                                concept_title=node.label,
                                reason=StalenessReason.WITHIN_EXPIRY_WINDOW,
                                severity="INFO",
                                status="FRESH",
                                stale_after=stale_dt,
                                days_remaining=days_left,
                                message="Concept is fresh",
                                details={
                                    "stale_after": node.stale_after,
                                    "days_remaining": days_left,
                                },
                            )
                        )
            else:
                items.append(
                    StalenessItem(
                        rule_id="FRS-001",
                        concept_id=node.id,
                        concept_title=node.label,
                        reason=StalenessReason.NO_EXPIRY,
                        severity="INFO",
                        status="FRESH",
                        stale_after=None,
                        days_remaining=None,
                        message="Concept has no expiration set",
                    )
                )

        # 2. Rule FRS-003 & FRS-005: Source Code Drift & Broken Reference
        for node in graph.nodes:
            if node.file_type not in (NodeType.OKF_CONCEPT, NodeType.OKF_INDEX):
                continue

            # A tombstone names code that moved on or went; neither is drift.
            if node.resource and node.status not in RETIRED_STATUSES:
                res_path = ws_root / node.resource
                if not res_path.exists() and is_external_reference(
                    ws_root, Path(node.source_file), node.resource, self.external_roots
                ):
                    continue
                if not res_path.exists():
                    msg = f"Referenced resource not on disk: {node.resource}"
                    items.append(
                        StalenessItem(
                            rule_id="FRS-005",
                            concept_id=node.id,
                            concept_title=node.label,
                            reason=StalenessReason.BROKEN_REFERENCE,
                            severity="ERROR",
                            status="STALE",
                            message=msg,
                            details={"resource": node.resource},
                        )
                    )
                elif check_git:
                    res_mtime = self._source_modified_at(res_path)
                    if node.timestamp:
                        doc_ts = _as_utc(node.timestamp)
                        if (
                            res_mtime is not None
                            and (res_mtime - doc_ts).total_seconds() > 86400
                        ):
                            drifted_ids.add(node.id)
                            msg = f"Source code modified after concept: {node.resource}"
                            items.append(
                                StalenessItem(
                                    rule_id="FRS-003",
                                    concept_id=node.id,
                                    concept_title=node.label,
                                    reason=StalenessReason.SOURCE_CODE_DRIFT_MTIME,
                                    severity="WARN",
                                    status="DRIFTED",
                                    message=msg,
                                    details={
                                        "resource": node.resource,
                                        "source_mtime": res_mtime.isoformat(),
                                        "concept_timestamp": node.timestamp,
                                    },
                                )
                            )

        for edge in graph.edges:
            if edge.target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            target_path = ws_root / edge.target
            source_path = node_map.get(edge.source)
            if (
                source_path
                and source_path.status in RETIRED_STATUSES
                and edge.relation
                in (RelationType.IMPLEMENTS_RESOURCE, RelationType.SOURCES_FROM)
            ):
                continue
            raw_target = str(edge.metadata.get("raw_target", edge.target))
            if not target_path.exists() and is_external_reference(
                ws_root,
                Path(source_path.source_file) if source_path else ws_root,
                raw_target,
                self.external_roots,
            ):
                continue
            if not target_path.exists():
                src_label = node_map.get(
                    edge.source,
                    GraphNode(
                        id=edge.source,
                        label=edge.source,
                        concept_type="Unknown",
                        domain="unknown",
                        source_file=edge.source,
                    ),
                ).label
                r_str = (
                    edge.relation.value
                    if hasattr(edge.relation, "value")
                    else str(edge.relation)
                )
                msg = (
                    f"Target '{edge.target}' (relation: {r_str}) does not exist on disk"
                )
                items.append(
                    StalenessItem(
                        rule_id="FRS-005",
                        concept_id=edge.source,
                        concept_title=src_label,
                        reason=StalenessReason.BROKEN_REFERENCE,
                        severity="ERROR",
                        status="STALE",
                        message=msg,
                        details={
                            "target": edge.target,
                            "relation": r_str,
                            "provenance": edge.provenance,
                        },
                    )
                )

        # 3. Rule FRS-002: Transitive Staleness Propagation
        stale_roots = hard_stale_ids | drifted_ids
        if stale_roots:
            for edge in graph.edges:
                rel_val = (
                    edge.relation.value
                    if hasattr(edge.relation, "value")
                    else str(edge.relation)
                )
                if (
                    rel_val in ("depends_on", "implements")
                    and edge.target in stale_roots
                    and edge.source not in hard_stale_ids
                ):
                    src_label = node_map.get(
                        edge.source,
                        GraphNode(
                            id=edge.source,
                            label=edge.source,
                            concept_type="Unknown",
                            domain="unknown",
                            source_file=edge.source,
                        ),
                    ).label
                    msg = f"Concept depends on stale/drifted upstream: {edge.target}"
                    items.append(
                        StalenessItem(
                            rule_id="FRS-002",
                            concept_id=edge.source,
                            concept_title=src_label,
                            reason=StalenessReason.TRANSITIVE_DEPENDENCY_STALE,
                            severity="WARN",
                            status="DEGRADED",
                            message=msg,
                            details={
                                "upstream_stale_id": edge.target,
                                "relation": rel_val,
                            },
                        )
                    )

        # 4. Rule FRS-004: Verification Age Expiration
        for node in graph.nodes:
            if node.file_type != NodeType.OKF_CONCEPT:
                continue
            trust_val = (
                node.trust_tier.value
                if hasattr(node.trust_tier, "value")
                else str(node.trust_tier)
            )
            if node.status == "stable" and trust_val == "unverified":
                msg = (
                    "Concept is marked 'status: stable' but contains "
                    "no passing verification assertion"
                )
                items.append(
                    StalenessItem(
                        rule_id="FRS-004",
                        concept_id=node.id,
                        concept_title=node.label,
                        reason=StalenessReason.UNVERIFIED_STABLE,
                        severity="WARN",
                        status="DEGRADED",
                        message=msg,
                        details={"status": node.status},
                    )
                )

        # 5. Rule FRS-006: Lifecycle Invariant Checks
        for edge in graph.edges:
            rel_val = (
                edge.relation.value
                if hasattr(edge.relation, "value")
                else str(edge.relation)
            )
            if rel_val in ("depends_on", "implements"):
                target_node = node_map.get(edge.target)
                if target_node and target_node.status in RETIRED_STATUSES:
                    src_label = node_map.get(
                        edge.source,
                        GraphNode(
                            id=edge.source,
                            label=edge.source,
                            concept_type="Unknown",
                            domain="unknown",
                            source_file=edge.source,
                        ),
                    ).label
                    msg = (
                        f"Active concept depends on {target_node.status} "
                        f"concept '{edge.target}'"
                    )
                    items.append(
                        StalenessItem(
                            rule_id="FRS-006",
                            concept_id=edge.source,
                            concept_title=src_label,
                            reason=StalenessReason.ARCHIVED_DEPENDENCY,
                            severity="WARN",
                            status="DEGRADED",
                            message=msg,
                            details={
                                "target_status": target_node.status,
                                "target": edge.target,
                                "relation": rel_val,
                            },
                        )
                    )

        total_evaluated = sum(
            1
            for n in graph.nodes
            if n.file_type in (NodeType.OKF_CONCEPT, NodeType.OKF_INDEX)
        )
        return FreshnessReport(
            evaluated_at=ref_dt,
            reference_time=ref_dt.isoformat(),
            total_concepts_evaluated=total_evaluated,
            items=items,
            strict=strict,
        )


def check_freshness(
    path: str | Path = "okf",
    as_of: datetime | str | None = None,
    workspace_root: str | Path | None = None,
    strict: bool = False,
    check_git: bool = True,
    warn_days: int = 14,
    external_roots: Sequence[str | Path] | None = None,
    history_root: Path | None = None,
    source_revision: str = "HEAD",
) -> FreshnessReport:
    """Convenience helper to check freshness across a directory."""
    t_obj = Path(path).resolve()
    ws = Path(workspace_root).resolve() if workspace_root else find_repo_root(t_obj)
    builder = KnowledgeGraphBuilder(workspace_root=ws, okf_root=t_obj)
    kg = builder.build_from_directory(t_obj)

    auditor = FreshnessAuditor(
        workspace_root=ws,
        warn_days=warn_days,
        external_roots=external_roots,
        history_root=history_root,
        source_revision=source_revision,
    )
    return auditor.audit(
        kg,
        as_of=as_of,
        strict=strict,
        warn_days=warn_days,
        check_git=check_git,
    )
