"""Answer whether a trial's agent worked without granting its payload."""

from alembic import op

revision = "7b1d5e0c93af"
down_revision = "c4e8a1b7d209"
branch_labels = None
depends_on = None

# A copy of `trial_policy.agent_worked_sql`; changing that rule takes a new revision.
_WORKED = """coalesce(trials.n_output_tokens, 0) > 0
    OR jsonb_path_exists(trials.harbor_payload, CAST('$ ? (\
@.agent_result.n_output_tokens > 0 \
|| @.step_results[*].agent_result.n_output_tokens > 0 \
|| (@.agent_info.name == "team-harness" \
&& @._ge_retained_metrics.known_completion_tokens > 0))' AS JSONPATH))"""


def upgrade() -> None:
    """Create the view with its owner's rights, so a reader needs no grant on `trials`.
    PostgreSQL's `security_invoker` would ask that reader for the payload again."""
    op.execute(f"""CREATE VIEW public.trial_agent_worked AS
SELECT trials.trial_id, ({_WORKED}) AS agent_worked
FROM public.trials""")


def downgrade() -> None:
    """Drop the view; it stores no rows."""
    op.execute("DROP VIEW public.trial_agent_worked")
