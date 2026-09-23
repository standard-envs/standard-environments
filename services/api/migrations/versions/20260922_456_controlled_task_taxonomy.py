"""456: persist controlled benchmark taxonomy decisions."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "456a1b2c3d4e"
down_revision: str | None = "211a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REGISTRY_TERMS = (
    (
        "v1",
        "domain",
        "general_cross_domain",
        "General & Cross-domain",
        "Broad, interdisciplinary, or everyday knowledge without one dominant field.",
        0,
    ),
    (
        "v1",
        "domain",
        "software_computing",
        "Software & Computing",
        "Computer science, programming, software systems, and information technology.",
        1,
    ),
    (
        "v1",
        "domain",
        "mathematics",
        "Mathematics",
        "Pure and applied mathematics, statistics, logic, and quantitative methods.",
        2,
    ),
    (
        "v1",
        "domain",
        "natural_sciences",
        "Natural Sciences",
        "Biology, chemistry, physics, earth science, and related empirical sciences.",
        3,
    ),
    (
        "v1",
        "domain",
        "engineering",
        "Engineering",
        "Design and analysis of physical, electrical, chemical, and built systems.",
        4,
    ),
    (
        "v1",
        "domain",
        "health_medicine",
        "Health & Medicine",
        "Clinical care, biomedical knowledge, public health, and health services.",
        5,
    ),
    (
        "v1",
        "domain",
        "business_operations",
        "Business & Operations",
        "Organizations, commerce, supply chains, management, and "
        "operational processes.",
        6,
    ),
    (
        "v1",
        "domain",
        "finance_accounting",
        "Finance & Accounting",
        "Financial markets, banking, investment, accounting, and financial reporting.",
        7,
    ),
    (
        "v1",
        "domain",
        "law_public_policy",
        "Law & Public Policy",
        "Legal systems, regulation, government policy, and public administration.",
        8,
    ),
    (
        "v1",
        "domain",
        "social_sciences",
        "Social Sciences",
        "Human societies, behavior, institutions, economics, and social research.",
        9,
    ),
    (
        "v1",
        "domain",
        "humanities_creative_arts",
        "Humanities & Creative Arts",
        "Language, history, philosophy, culture, literature, and creative practice.",
        10,
    ),
    (
        "v1",
        "domain",
        "cybersecurity",
        "Cybersecurity",
        "Security, privacy, threats, vulnerabilities, and defensive practices.",
        11,
    ),
    (
        "v1",
        "capability",
        "knowledge_question_answering",
        "Knowledge & Question Answering",
        "Recall or apply knowledge to answer questions accurately.",
        0,
    ),
    (
        "v1",
        "capability",
        "research_information_retrieval",
        "Research & Information Retrieval",
        "Find, select, and synthesize information from available sources.",
        1,
    ),
    (
        "v1",
        "capability",
        "analysis_reasoning",
        "Analysis & Reasoning",
        "Infer, compare, diagnose, or solve through multi-step reasoning.",
        2,
    ),
    (
        "v1",
        "capability",
        "planning_optimization",
        "Planning & Optimization",
        "Construct plans, schedules, routes, or resource-optimal decisions.",
        3,
    ),
    (
        "v1",
        "capability",
        "data_analysis_modeling",
        "Data Analysis & Modeling",
        "Transform, analyze, visualize, or model structured and numeric data.",
        4,
    ),
    (
        "v1",
        "capability",
        "coding_software_maintenance",
        "Coding & Software Maintenance",
        "Create, modify, debug, test, or review software artifacts.",
        5,
    ),
    (
        "v1",
        "capability",
        "scientific_experimentation",
        "Scientific Experimentation",
        "Design, execute, or interpret experiments and scientific procedures.",
        6,
    ),
    (
        "v1",
        "capability",
        "perception_multimodal_understanding",
        "Perception & Multimodal Understanding",
        "Interpret images, audio, video, diagrams, or mixed-modal evidence.",
        7,
    ),
    (
        "v1",
        "capability",
        "memory_context_management",
        "Memory & Context Management",
        "Retain, retrieve, and organize information across extended interactions.",
        8,
    ),
    (
        "v1",
        "capability",
        "tool_api_use",
        "Tool & API Use",
        "Select and invoke tools or programmatic interfaces correctly.",
        9,
    ),
    (
        "v1",
        "capability",
        "computer_gui_use",
        "Computer & GUI Use",
        "Operate visual computer interfaces through user-level interactions.",
        10,
    ),
    (
        "v1",
        "capability",
        "workflow_execution",
        "Workflow Execution",
        "Complete a multi-step operational process with stateful dependencies.",
        11,
    ),
    (
        "v1",
        "capability",
        "content_transformation",
        "Content Transformation",
        "Translate, summarize, extract, rewrite, or reformat supplied content.",
        12,
    ),
    (
        "v1",
        "capability",
        "communication_support",
        "Communication & Support",
        "Conduct conversations or produce audience-appropriate guidance and support.",
        13,
    ),
    (
        "v1",
        "capability",
        "games_simulation",
        "Games & Simulation",
        "Act strategically within games, simulations, or rule-bound worlds.",
        14,
    ),
    (
        "v1",
        "capability",
        "safety_robustness",
        "Safety & Robustness",
        "Resist harmful, deceptive, adversarial, or distribution-shifted conditions.",
        15,
    ),
    (
        "v1",
        "environment",
        "text_only",
        "Text-only",
        "A text exchange without an external interactive system.",
        0,
    ),
    (
        "v1",
        "environment",
        "terminal_shell",
        "Terminal/Shell",
        "A command-line shell and its accessible processes or filesystem.",
        1,
    ),
    (
        "v1",
        "environment",
        "code_repository",
        "Code Repository",
        "A source repository whose files and history form the task state.",
        2,
    ),
    (
        "v1",
        "environment",
        "web_browser",
        "Web Browser",
        "Web pages operated or inspected through a browser.",
        3,
    ),
    (
        "v1",
        "environment",
        "desktop_gui",
        "Desktop GUI",
        "Native desktop applications operated through a graphical interface.",
        4,
    ),
    (
        "v1",
        "environment",
        "api_service",
        "API/Service",
        "A remote or local service operated through a programmatic interface.",
        5,
    ),
    (
        "v1",
        "environment",
        "database",
        "Database",
        "A database queried or modified as the primary task environment.",
        6,
    ),
    (
        "v1",
        "environment",
        "game_simulator",
        "Game/Simulator",
        "An interactive game or simulated world with evolving state.",
        7,
    ),
    (
        "v1",
        "environment",
        "physical_robotic",
        "Physical/Robotic",
        "A physical or robotic system observed or controlled by the agent.",
        8,
    ),
)


def upgrade() -> None:
    op.drop_constraint(
        op.f("ck_dataset_pipeline_runs_stage_closed"),
        "dataset_pipeline_runs",
        type_="check",
    )
    op.create_check_constraint(
        "stage_closed",
        "dataset_pipeline_runs",
        "stage IN ('queued','prepare','convert','curate','classify','publish',"
        "'verify','replay','cleanup','complete')",
    )
    op.add_column(
        "dataset_pipeline_runs", sa.Column("taxonomy_report_digest", sa.Text())
    )
    op.add_column(
        "dataset_pipeline_runs", sa.Column("classification_total", sa.Integer())
    )
    op.add_column(
        "dataset_pipeline_runs",
        sa.Column("classification_unresolved_total", sa.Integer()),
    )
    op.create_check_constraint(
        "taxonomy_report_digest_format",
        "dataset_pipeline_runs",
        "taxonomy_report_digest ~ '^sha256:[0-9a-f]{64}$'",
    )
    op.create_check_constraint(
        "classification_metrics_nonnegative",
        "dataset_pipeline_runs",
        "(classification_total IS NULL OR classification_total >= 0) AND "
        "(classification_unresolved_total IS NULL OR "
        "classification_unresolved_total >= 0)",
    )
    terms = op.create_table(
        "task_taxonomy_registry_terms",
        sa.Column("taxonomy_version", sa.Text(), primary_key=True),
        sa.Column("axis", sa.Text(), primary_key=True),
        sa.Column("term_key", sa.Text(), primary_key=True),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "taxonomy_version", "axis", "label", name="uq_taxonomy_registry_label"
        ),
        sa.CheckConstraint(
            "axis IN ('domain','capability','environment')", name="axis_closed"
        ),
        sa.CheckConstraint(
            "length(term_key) > 0 AND length(label) > 0 AND length(definition) > 0",
            name="text_nonempty",
        ),
        sa.CheckConstraint("sort_order >= 0", name="sort_order_non_negative"),
    )
    op.bulk_insert(
        terms,
        [
            {
                "taxonomy_version": version,
                "axis": axis,
                "term_key": key,
                "label": label,
                "definition": definition,
                "sort_order": order,
            }
            for version, axis, key, label, definition, order in REGISTRY_TERMS
        ],
    )
    op.create_table(
        "task_taxonomy_classification_runs",
        sa.Column(
            "classification_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("evidence_digest", sa.Text(), nullable=False),
        sa.Column("taxonomy_version", sa.Text(), nullable=False),
        sa.Column("classifier_version", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("requested_model", sa.Text(), nullable=False),
        sa.Column("resolved_model", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("fallback_reason", sa.Text(), nullable=True),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(30, 18), nullable=True),
        sa.Column("report_digest", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("status IN ('accepted','unresolved')", name="status_closed"),
        sa.CheckConstraint(
            "cost_usd IS NULL OR cost_usd >= 0", name="cost_non_negative"
        ),
        sa.CheckConstraint(
            "evidence_digest ~ '^sha256:[0-9a-f]{64}$'", name="evidence_digest_format"
        ),
        sa.CheckConstraint(
            "report_digest ~ '^sha256:[0-9a-f]{64}$'", name="report_digest_format"
        ),
        sa.UniqueConstraint(
            "classification_id",
            "task_id",
            "taxonomy_version",
            name="uq_taxonomy_classification_identity",
        ),
    )
    op.create_index(
        "ix_task_taxonomy_classification_task_created",
        "task_taxonomy_classification_runs",
        ["task_id", "created_at"],
    )
    op.create_index(
        "ix_task_taxonomy_classification_evidence",
        "task_taxonomy_classification_runs",
        ["evidence_digest", "taxonomy_version", "classifier_version"],
    )
    op.create_index(
        "ix_task_taxonomy_unresolved_retry",
        "task_taxonomy_classification_runs",
        [
            "taxonomy_version",
            "classifier_version",
            "status",
            "task_id",
            "created_at",
        ],
    )
    op.create_index(
        "ix_canonical_dataset_tasks_task_dataset",
        "canonical_dataset_tasks",
        ["task_id", "dataset_id"],
    )
    op.create_table(
        "task_taxonomy_assignments",
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("tasks.task_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("taxonomy_version", sa.Text(), primary_key=True),
        sa.Column("axis", sa.Text(), primary_key=True),
        sa.Column("term_key", sa.Text(), primary_key=True),
        sa.Column(
            "classification_id",
            sa.Uuid(),
            nullable=False,
        ),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("is_primary", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ("taxonomy_version", "axis", "term_key"),
            (
                "task_taxonomy_registry_terms.taxonomy_version",
                "task_taxonomy_registry_terms.axis",
                "task_taxonomy_registry_terms.term_key",
            ),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("classification_id", "task_id", "taxonomy_version"),
            (
                "task_taxonomy_classification_runs.classification_id",
                "task_taxonomy_classification_runs.task_id",
                "task_taxonomy_classification_runs.taxonomy_version",
            ),
            name="fk_taxonomy_assignment_classification_identity",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "axis IN ('domain','capability','environment')", name="axis_closed"
        ),
        sa.CheckConstraint(
            "confidence >= 0 AND confidence <= 1", name="confidence_probability"
        ),
    )
    op.create_index(
        "uq_task_taxonomy_primary_assignment",
        "task_taxonomy_assignments",
        ["task_id", "taxonomy_version", "axis"],
        unique=True,
        postgresql_where=sa.text("is_primary"),
    )
    op.create_index(
        "ix_task_taxonomy_assignment_lookup",
        "task_taxonomy_assignments",
        ["taxonomy_version", "axis", "term_key", "task_id"],
    )
    op.execute(
        """
        CREATE FUNCTION reject_task_taxonomy_classification_change() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
          IF TG_OP = 'DELETE'
             AND pg_trigger_depth() > 1
             AND NOT EXISTS (
               SELECT 1 FROM tasks WHERE task_id = OLD.task_id
             ) THEN
            RETURN OLD;
          END IF;
          RAISE EXCEPTION 'task taxonomy classification runs are append-only'
            USING ERRCODE = '23000';
        END $$;
        CREATE TRIGGER trg_task_taxonomy_classification_immutable
          BEFORE UPDATE OR DELETE ON task_taxonomy_classification_runs
          FOR EACH ROW EXECUTE FUNCTION reject_task_taxonomy_classification_change();
        """
    )


def downgrade() -> None:
    evidence_exists = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM task_taxonomy_assignments) "
            "OR EXISTS (SELECT 1 FROM task_taxonomy_classification_runs)"
        )
    )
    if evidence_exists:
        raise RuntimeError("cannot downgrade after taxonomy evidence exists")
    op.drop_index(
        "ix_canonical_dataset_tasks_task_dataset",
        table_name="canonical_dataset_tasks",
    )
    op.drop_index(
        "ix_task_taxonomy_assignment_lookup", table_name="task_taxonomy_assignments"
    )
    op.drop_index(
        "uq_task_taxonomy_primary_assignment", table_name="task_taxonomy_assignments"
    )
    op.drop_table("task_taxonomy_assignments")
    op.execute(
        "DROP TRIGGER trg_task_taxonomy_classification_immutable "
        "ON task_taxonomy_classification_runs"
    )
    op.execute("DROP FUNCTION reject_task_taxonomy_classification_change()")
    op.drop_index(
        "ix_task_taxonomy_classification_evidence",
        table_name="task_taxonomy_classification_runs",
    )
    op.drop_index(
        "ix_task_taxonomy_unresolved_retry",
        table_name="task_taxonomy_classification_runs",
    )
    op.drop_index(
        "ix_task_taxonomy_classification_task_created",
        table_name="task_taxonomy_classification_runs",
    )
    op.drop_table("task_taxonomy_classification_runs")
    op.drop_table("task_taxonomy_registry_terms")
    op.drop_constraint(
        op.f("ck_dataset_pipeline_runs_classification_metrics_nonnegative"),
        "dataset_pipeline_runs",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_dataset_pipeline_runs_taxonomy_report_digest_format"),
        "dataset_pipeline_runs",
        type_="check",
    )
    op.drop_column("dataset_pipeline_runs", "classification_unresolved_total")
    op.drop_column("dataset_pipeline_runs", "classification_total")
    op.drop_column("dataset_pipeline_runs", "taxonomy_report_digest")
    op.drop_constraint(
        op.f("ck_dataset_pipeline_runs_stage_closed"),
        "dataset_pipeline_runs",
        type_="check",
    )
    op.execute(
        "UPDATE dataset_pipeline_runs SET stage = 'curate' WHERE stage = 'classify'"
    )
    op.create_check_constraint(
        "stage_closed",
        "dataset_pipeline_runs",
        "stage IN ('queued','prepare','convert','curate','publish','verify',"
        "'replay','cleanup','complete')",
    )
