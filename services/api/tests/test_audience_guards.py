"""The two read contexts never meet: a benchmark context has no account, and a bulk
`reader` column always reads as one."""

from uuid import uuid4

import pytest

from ge_api.db.tables import JobSubmission, User
from ge_api.services.benchmark_access import shared_group, shared_job
from ge_api.services.task_access import visible_to
from ge_core.ports.identity import Principal, Role

ACCOUNT = Principal(user_id="reader", role=Role.LAB)


@pytest.mark.parametrize(
    "build",
    [
        lambda: visible_to(ACCOUNT, benchmark_id=uuid4()),
        lambda: shared_job(ACCOUNT, JobSubmission.job_id, benchmark_id=uuid4()),
    ],
    ids=["visible_to", "shared_job"],
)
def test_a_benchmark_context_with_an_account_raises(build) -> None:
    """A benchmark context stands for an identity-free audience, never an account's."""
    with pytest.raises(ValueError, match="identity-free"):
        build()


@pytest.mark.parametrize(
    "build",
    [
        lambda: visible_to(None, reader=User.user_id.expression),
        lambda: shared_group(None, reader=User.user_id.expression),
        lambda: shared_job(None, JobSubmission.job_id, reader=User.user_id.expression),
    ],
    ids=["visible_to", "shared_group", "shared_job"],
)
def test_a_reader_column_without_an_account_raises(build) -> None:
    """A reader column with no account would read as the anonymous audience, so it
    is refused rather than granting that audience under a reader's name."""
    with pytest.raises(ValueError, match="only with a principal"):
        build()
