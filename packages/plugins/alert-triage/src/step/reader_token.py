"""A short-lived Cloud Monitoring and Logging read token, for the triage role to carry."""

from google.auth import default
from google.auth.impersonated_credentials import Credentials
from google.auth.transport.requests import Request

#: The documented scopes; IAM roles, not the scope, bound what this token may read. Error Reporting
#: publishes only cloud-platform, so the reader account keeps its narrow roles for Monitoring/Logging.
SCOPES = [
    "https://www.googleapis.com/auth/monitoring.read",
    "https://www.googleapis.com/auth/logging.read",
    "https://www.googleapis.com/auth/cloud-platform",
]
LIFETIME_SECONDS = 3600


def reader_token(project: str, account: str) -> str:
    """Mint a token of the read-only service account `account`, as the job's own account.
    The job's own token can read this run's secrets, so the sandbox is never handed it."""
    source, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    reader = Credentials(
        source_credentials=source,
        target_principal=f"{account}@{project}.iam.gserviceaccount.com",
        target_scopes=SCOPES,
        lifetime=LIFETIME_SECONDS,
    )
    reader.refresh(Request())
    return str(reader.token)
