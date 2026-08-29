"""GCP Batch execution lane (ticket 121).

One GE job becomes two Batch jobs: an *agent* phase (``harbor run`` with
verification disabled) and a *grader* phase (a Harbor regrade of the agent
phase's recorded outputs). Both run the same ``LocalHarborRunner`` inside the
VM; the worker only stages manifests, mints jobs, polls, and materialises the
result tree back. VMs are private (no external IP); nothing reaches them.
"""
