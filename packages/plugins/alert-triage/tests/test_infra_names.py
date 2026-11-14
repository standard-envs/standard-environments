"""The names the step reads at run time are the names Terraform grants the job's account."""

from __future__ import annotations

import re

from at_support import REPO_ROOT
from step_world import step_module

TERRAFORM = (REPO_ROOT / "infra/control-plane/dev/alert_triage.tf").read_text()


def _granted_secrets() -> set[str]:
    """The secret names in `var.alert_triage_secrets`'s default list."""
    block = re.search(r'variable "alert_triage_secrets" \{.*?default = \[(.*?)\]', TERRAFORM, re.S)
    assert block, "alert_triage.tf names no default secret list"
    return set(re.findall(r'"([^"]+)"', block.group(1)))


def test_every_secret_the_step_and_intake_read_is_granted():
    """Every secret the step and intake read is granted."""
    credentials = step_module("step.credentials")
    store = step_module("intake.secret_store")
    read = {
        credentials.GITHUB_APP_SECRET,
        credentials.SLACK_TOKEN_SECRET,
        store.GMAIL_CLIENT_SECRET,
        store.GMAIL_TOKEN_SECRET,
        # `before` signs the executor in with the card's GitHub sign-in.
        store.GITHUB_TOKEN_SECRET,
    }
    assert read == _granted_secrets()


def test_the_reader_account_the_step_impersonates_is_the_one_terraform_creates():
    """The reader account the step impersonates is the one terraform creates."""
    settings = step_module("step.settings").load_settings()
    created = re.search(
        r'resource "google_service_account" "alert_triage_reader" \{.*?account_id\s*=\s*"([^"]+)"', TERRAFORM, re.S
    )
    assert created and created.group(1) == settings.reader_account


def test_the_topic_gmail_is_told_to_publish_to_is_the_one_the_worker_subscribes_to():
    """The watch names a topic; `plugin_trigger.tf` subscribes the worker to that same topic."""
    sources = step_module("intake.sources")
    trigger = (REPO_ROOT / "infra/control-plane/dev/plugin_trigger.tf").read_text()
    topics = re.findall(r'\btopic\s*=\s*"([^"]+)"', trigger)
    assert sources.WATCH_TOPIC in topics


def test_each_triage_account_is_given_roles_in_one_place_only():
    """The plan tests pin one binding per account; a role given to it anywhere else would go unpinned."""
    root = REPO_ROOT / "infra/control-plane/dev"
    for account in ("alert_triage_reader", "alert_triage_resolver"):
        member = f"google_service_account.{account}.email"
        named = {path.name: path.read_text().count(member) for path in sorted(root.glob("*.tf"))}
        assert {name: count for name, count in named.items() if count} == {"alert_triage.tf": 1}, account
