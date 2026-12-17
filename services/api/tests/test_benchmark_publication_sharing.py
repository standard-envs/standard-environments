"""Publication and sharing decisions with query-aware, database-free doubles."""

from datetime import datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services import benchmark_publishing as publishing
from ge_api.services import benchmark_sharing as sharing
from ge_api.services import (
    campaign_comparison,
    campaigns,
    canonical_task_counts,
    live_changes,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
)
from ge_core.ports.identity import Principal, Role

BENCHMARK = UUID("00000000-0000-0000-0000-000000000001")
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="operator", role=Role.ADMIN)
EDITOR = Principal(user_id="editor", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)


class ShareSession:
    """Answer grant queries from fake accounts and a fake grant store."""

    def __init__(self, users, *, deleted=()):
        """Start with account rows and no grants."""
        self.users = list(users)
        self.deleted = set(deleted)
        self.grants = {}

    async def scalars(self, statement):
        """Resolve the actual normalized email against sign-in-capable accounts."""
        compiled = statement.compile(dialect=postgresql.dialect())
        assert statement.column_descriptions[0]["entity"] is sharing.User
        criteria = [
            str(condition.compile(dialect=postgresql.dialect()))
            for condition in statement._where_criteria
        ]
        rows = list(self.users)
        if any("lower(users.email) =" in condition for condition in criteria):
            email = compiled.params["lower_1"]
            rows = [u for u in rows if u.email is not None and u.email.lower() == email]
        identity = next(
            (
                condition
                for condition, text in zip(
                    statement._where_criteria, criteria, strict=True
                )
                if "users.is_active IS true" in text and "identity_deletions" in text
            ),
            None,
        )
        if identity is not None and identity.operator is sa.sql.operators.or_:
            rows = [u for u in rows if u.is_active or u.user_id not in self.deleted]
        else:
            if any("users.is_active IS true" in condition for condition in criteria):
                rows = [u for u in rows if u.is_active]
            if any("identity_deletions" in condition for condition in criteria):
                rows = [u for u in rows if u.user_id not in self.deleted]
        if statement._limit_clause is not None:
            rows = rows[: statement._limit_clause.value]
        return rows

    def apply_grant(self, statement):
        """Apply the statement's insert or conflict-update values to the fake store."""
        compiled = statement.compile(dialect=postgresql.dialect())
        params = compiled.params
        assert statement.table.name == "custom_benchmark_shares"
        assert "ON CONFLICT" in str(compiled)
        key = (params["benchmark_id"], params["user_id"])
        old = self.grants.get(key)
        self.grants[key] = {
            "can_edit": params["can_edit"] if old is None else params["param_1"],
            "granted_by": params["granted_by"] if old is None else params["param_2"],
        }
        return old is None, old

    async def scalar(self, statement):
        """An Edit grant returns its recipient only when it was newly created."""
        compiled = statement.compile(dialect=postgresql.dialect())
        created, _old = self.apply_grant(statement)
        return compiled.params["user_id"] if created else None

    async def execute(self, statement):
        """A View grant reports whether it was new and whether Edit was removed."""
        compiled = statement.compile(dialect=postgresql.dialect())
        created, old = self.apply_grant(statement)
        downgraded = compiled.params["user_id"] if old and old["can_edit"] else None
        return OneRow((created, downgraded))


class OneRow:
    """A single result row, matching the part of SQLAlchemy's result used here."""

    def __init__(self, value):
        """Keep the independently computed result tuple."""
        self.value = value

    def one(self):
        """Return the sole row."""
        return self.value


def account(user_id: str, email: str | None, *, active: bool = True):
    """A fake user with the production fields used by the lookup."""
    return SimpleNamespace(user_id=user_id, email=email, is_active=active)


@pytest.fixture
def grants(monkeypatch):
    """Keep permission and queue doubles specific to this benchmark and viewer."""
    state = SimpleNamespace(session=None, events=[])
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, owner_id=OWNER.user_id)

    async def manager(session, principal, benchmark_id):
        """Return the owner's benchmark only for its actual caller."""
        assert session is state.session
        assert principal is OWNER
        assert benchmark_id == BENCHMARK
        state.events.append("manager")
        return benchmark

    async def approved(session, benchmark_id, *, adding=()):
        """Record a member check for this benchmark without touching a database."""
        assert session is state.session
        assert benchmark_id == BENCHMARK
        assert not adding
        state.events.append("approved")

    async def queue(session, benchmark_id):
        """Record the score refresh asked for by a new grant."""
        assert session is state.session
        assert benchmark_id == BENCHMARK
        state.events.append("queue")

    async def notice(session, benchmark_id, *, recipients):
        """Record a comparison-definition notice for the named recipients."""
        assert session is state.session
        assert benchmark_id == BENCHMARK
        state.events.append(("notice", tuple(recipients)))

    monkeypatch.setattr(sharing, "require_grant_change", manager)
    monkeypatch.setattr(sharing, "require_approved_members", approved)
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", queue)
    monkeypatch.setattr(live_changes, "notify_comparison_definition", notice)
    return state


async def test_duplicate_email_is_refused_without_grant_or_member_check(grants):
    """Two active accounts with the same normalized email are never picked."""
    grants.session = ShareSession(
        [account("one", "Reader@Example.com"), account("two", "reader@example.com")]
    )

    with pytest.raises(CustomBenchmarkInvalid, match="exact email of one active"):
        await sharing.grant_benchmark(
            grants.session, OWNER, BENCHMARK, " READER@example.com ", can_edit=True
        )

    assert grants.session.grants == {}
    assert grants.events == ["manager"]


async def test_edit_grant_normalizes_email_and_only_queues_on_creation(grants):
    """A repeated Edit grant updates the same account without another queue ask."""
    grants.session = ShareSession(
        [
            account("guest", "Reader@Example.com"),
            account("other", "other@example.com"),
            account("inactive", "reader@example.com", active=False),
        ]
    )

    await sharing.grant_benchmark(
        grants.session, OWNER, BENCHMARK, " READER@example.com ", can_edit=True
    )
    await sharing.grant_benchmark(
        grants.session, OWNER, BENCHMARK, "reader@example.com", can_edit=True
    )

    assert grants.session.grants == {
        (BENCHMARK, "guest"): {"can_edit": True, "granted_by": "owner"}
    }
    assert grants.events == ["manager", "approved", "queue", "manager", "approved"]


async def test_view_grant_downgrade_notifies_only_the_existing_editor(grants):
    """An Edit-to-View change wakes the recipient without a new access queue."""
    grants.session = ShareSession([account("guest", "reader@example.com")])
    grants.session.grants[(BENCHMARK, "guest")] = {
        "can_edit": True,
        "granted_by": "old-owner",
    }

    await sharing.grant_benchmark(
        grants.session, OWNER, BENCHMARK, "reader@example.com", can_edit=False
    )

    assert grants.session.grants[(BENCHMARK, "guest")] == {
        "can_edit": False,
        "granted_by": "owner",
    }
    assert grants.events == ["manager", "approved", ("notice", ("guest",))]


async def test_new_view_grant_queues_without_downgrade_notice(grants):
    """A new View grant opens access but does not report a downgrade."""
    grants.session = ShareSession([account("guest", "reader@example.com")])

    await sharing.grant_benchmark(
        grants.session, OWNER, BENCHMARK, "reader@example.com", can_edit=False
    )

    assert grants.session.grants[(BENCHMARK, "guest")]["can_edit"] is False
    assert grants.events == ["manager", "approved", "queue"]


async def test_owner_missing_and_deleted_accounts_cannot_receive_grants(grants):
    """A grant needs one active non-owner account with a live identity."""
    grants.session = ShareSession(
        [
            account("owner", "owner@example.com"),
            account("deleted", "deleted@example.com"),
        ],
        deleted={"deleted"},
    )

    with pytest.raises(CustomBenchmarkInvalid, match="owner already has access"):
        await sharing.grant_benchmark(
            grants.session, OWNER, BENCHMARK, "owner@example.com", can_edit=True
        )
    for email in ("missing@example.com", "deleted@example.com"):
        with pytest.raises(CustomBenchmarkInvalid, match="exact email of one active"):
            await sharing.grant_benchmark(
                grants.session, OWNER, BENCHMARK, email, can_edit=True
            )

    assert grants.session.grants == {}
    assert grants.events == ["manager", "manager", "manager"]


async def test_share_changes_lock_before_owner_check_and_refuse_editors(monkeypatch):
    """Owners and operators may manage grants; editors cannot re-share. A manager is
    checked unlocked, then takes the review key before prompt-source and `FOR SHARE`."""
    session = object()
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, owner_id="owner")
    events: list[object] = []

    async def lock(actual_session, benchmark_id, *, shared):
        """Model the requested lock and record when it was taken."""
        assert actual_session is session
        assert benchmark_id == BENCHMARK
        assert shared is True
        events.append("lock")

    async def review_key(actual_session, benchmark_id):
        """Record the benchmark's exclusive review key, which review writers share."""
        assert actual_session is session
        assert benchmark_id == BENCHMARK
        events.append("review key")

    async def load(actual_session, principal, benchmark_id, *, edit, for_share):
        """Return this benchmark through the share lookup, recording if it locked."""
        assert actual_session is session
        assert principal in (OWNER, ADMIN, EDITOR, STRANGER)
        assert benchmark_id == BENCHMARK
        assert edit is False
        events.append(("load", principal.user_id, for_share))
        if principal is STRANGER:
            raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
        return benchmark

    monkeypatch.setattr(sharing, "lock_source", lock)
    monkeypatch.setattr(sharing, "lock_benchmark_reviews", review_key)
    monkeypatch.setattr(sharing, "load_owned", load)

    assert await sharing.require_grant_change(session, OWNER, BENCHMARK) is benchmark
    assert await sharing.require_grant_change(session, ADMIN, BENCHMARK) is benchmark
    for refused in (EDITOR, STRANGER):
        with pytest.raises(CustomBenchmarkNotFound):
            await sharing.require_grant_change(session, refused, BENCHMARK)
    assert events == [
        ("load", "owner", False),
        "review key",
        "lock",
        ("load", "owner", True),
        ("load", "operator", False),
        "review key",
        "lock",
        ("load", "operator", True),
        ("load", "editor", False),
        ("load", "stranger", False),
    ]


async def test_generated_members_are_checked_in_existing_and_added_versions():
    """An unapproved existing member or newly added version prevents sharing."""
    existing, adding, safe = UUID(int=10), UUID(int=11), UUID(int=12)

    class ApprovalSession:
        """Evaluate the requested member and added-ID query against fake tasks."""

        def __init__(self):
            """Start with an approved existing member and one unapproved version."""
            self.members = {BENCHMARK: {existing}}
            self.origins = {existing: None, adding: "unapproved", safe: None}

        async def scalar(self, statement):
            """Honor the benchmark, added IDs and origin bound in the query."""
            compiled = statement.compile(dialect=postgresql.dialect())
            sql, params = str(compiled), compiled.params
            assert "custom_benchmark_tasks.benchmark_id =" in sql
            assert "tasks.generated_origin =" in sql
            existing_ids = self.members.get(params["benchmark_id_1"], set())
            added_ids = set(params["task_id_1"])
            if " OR tasks.task_id IN " in sql:
                candidates = existing_ids | added_ids
            elif " AND tasks.task_id IN " in sql:
                candidates = existing_ids & added_ids
            else:
                raise AssertionError("unsupported member-selection query")
            return any(
                self.origins.get(task_id) == params["generated_origin_1"]
                for task_id in candidates
            )

    session = ApprovalSession()
    with pytest.raises(CustomBenchmarkInvalid, match="security approval"):
        await sharing.require_approved_members(session, BENCHMARK, adding=[adding])
    await sharing.require_approved_members(session, BENCHMARK, adding=[safe])
    session.origins[existing] = "unapproved"
    with pytest.raises(CustomBenchmarkInvalid, match="security approval"):
        await sharing.require_approved_members(session, BENCHMARK)


@pytest.mark.parametrize(
    ("caller", "offered"),
    [(OWNER, ["alpha", "zeta"]), (ADMIN, ["beta", "operator"])],
)
async def test_share_candidates_honor_account_and_benchmark_filters(
    monkeypatch, caller, offered
):
    """Only active, unique, unshared non-owner emails in the caller's shared
    organization are offered in order, whoever owns the benchmark."""
    users = [
        account("zeta", "zeta@example.com"),
        account("owner", "owner@example.com"),
        account("shared", "shared@example.com"),
        account("duplicate-a", "Duplicate@example.com"),
        account("duplicate-b", "duplicate@example.com"),
        account("inactive", "inactive@example.com", active=False),
        account("deleted", "deleted@example.com"),
        account("no-email", None),
        account("empty", ""),
        account("alpha", "alpha@example.com"),
        account("beta", "beta@example.com"),
        account("gamma", "gamma@example.com"),
        account("operator", "operator@example.com"),
    ]
    team = {u.user_id for u in users} - {"beta", "gamma", "operator"}
    kinds = {"team": "shared", "elsewhere": "shared", "staff": "internal"}
    members = {
        *{(user, "team") for user in team},
        ("beta", "elsewhere"),
        ("operator", "elsewhere"),
        ("owner", "staff"),
        ("gamma", "staff"),
    }
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, owner_id="owner")
    events = []

    class CandidateSession:
        """Apply the selection and order requested by the candidates query."""

        async def scalars(self, statement):
            """Return accounts according to its actual predicates and owner bind."""
            assert statement.column_descriptions[0]["entity"] is sharing.User
            compiled = statement.compile(dialect=postgresql.dialect())
            params = compiled.params
            criteria = [
                str(c.compile(dialect=postgresql.dialect()))
                for c in statement._where_criteria
            ]
            rows = list(users)
            active = [u for u in users if u.is_active and u.user_id != "deleted"]
            identity = next(
                (
                    condition
                    for condition, text in zip(
                        statement._where_criteria, criteria, strict=True
                    )
                    if "users.is_active IS true" in text
                    and "identity_deletions" in text
                ),
                None,
            )
            if identity is not None:
                if identity.operator is sa.sql.operators.or_:
                    rows = [u for u in rows if u.is_active or u.user_id != "deleted"]
                else:
                    assert identity.operator is sa.sql.operators.and_
                    rows = [u for u in rows if u in active]
            if any(c == "users.email IS NOT NULL" for c in criteria):
                rows = [u for u in rows if u.email is not None]
            if "email_1" in params:
                rows = [
                    u
                    for u in rows
                    if u.email is not None and u.email != params["email_1"]
                ]
            if "user_id_1" in params:
                rows = [u for u in rows if u.user_id != params["user_id_1"]]
            if any("users.user_id NOT IN" in c for c in criteria):
                shared = {BENCHMARK: {"shared"}}.get(params["benchmark_id_1"], set())
                rows = [u for u in rows if u.user_id not in shared]
            for condition in statement._where_criteria:
                scoped = condition.compile(dialect=postgresql.dialect())
                if "organization_members" not in str(scoped):
                    continue
                assert condition.operator is sa.sql.operators.in_op
                bound = scoped.params
                viewer = [v for k, v in bound.items() if k.startswith("user_id")]
                wanted = {
                    getattr(v, "value", v)
                    for k, v in bound.items()
                    if k.startswith("kind")
                }
                teams = {
                    org
                    for user, org in members
                    if [user] == viewer and kinds[org] in wanted
                }
                rows = [
                    u for u in rows if any((u.user_id, org) in members for org in teams)
                ]
            if any("lower(users.email) NOT IN" in c for c in criteria):
                counts: dict[str, int] = {}
                for user in active:
                    if user.email is not None:
                        key = user.email.lower()
                        counts[key] = counts.get(key, 0) + 1
                duplicated = {
                    email
                    for email, count in counts.items()
                    if count > params["count_1"]
                }
                rows = [
                    u
                    for u in rows
                    if u.email is not None and u.email.lower() not in duplicated
                ]
            if statement._order_by_clauses:
                rows.sort(
                    key=lambda u: (u.email is None, (u.email or "").lower(), u.user_id)
                )
            return rows

    session = CandidateSession()

    async def manager(actual_session, principal, benchmark_id):
        """The owner or an operator gets the owner's benchmark's candidate list."""
        assert actual_session is session
        assert principal is caller
        assert benchmark_id == BENCHMARK
        events.append("manager")
        return benchmark

    async def approved(actual_session, benchmark_id, *, adding=()):
        """Check the members of the requested benchmark first."""
        assert actual_session is session
        assert benchmark_id == BENCHMARK
        assert not adding
        events.append("approved")

    monkeypatch.setattr(sharing, "require_share_manager", manager)
    monkeypatch.setattr(sharing, "require_approved_members", approved)

    result = await sharing.share_candidates(session, caller, BENCHMARK)

    assert [user.user_id for user in result] == offered
    assert events == ["manager", "approved"]


@pytest.fixture
def publisher(monkeypatch):
    """Model one benchmark, its listings and the side effects its writer asks for."""
    benchmark = SimpleNamespace(
        benchmark_id=BENCHMARK,
        owner_id="owner",
        visibility="private",
        archived_at=None,
        deletion_started_at=None,
        published_at=None,
        published_by=None,
    )
    state = SimpleNamespace(benchmark=benchmark, events=[], unapproved=False)

    class Session:
        """Answer listing/settings queries by the actual benchmark filter."""

        def __init__(self):
            """Start with no listings, settings or pending additions."""
            self.listings = {}
            self.settings = {}
            self.pending = []
            self.added = []

        async def scalar(self, statement):
            """Return the selected listing or setup for its bound benchmark ID."""
            column = list(statement.selected_columns)[0]
            table = column.table.name
            selected = statement.column_descriptions[0]["name"]
            if not statement._where_criteria:
                records = (
                    self.listings if table == "public_benchmarks" else self.settings
                )
                state.events.append(("read", table, None))
                return next(iter(records.values()), None)
            assert len(statement._where_criteria) == 1
            criterion = statement._where_criteria[0]
            assert criterion.operator is sa.sql.operators.eq
            assert criterion.left.table.name == table
            benchmark_id = criterion.right.value
            state.events.append(("read", table, benchmark_id))
            if table == "public_benchmarks":
                assert criterion.left.key == "benchmark_id"
                assert selected == "listing_id"
                return self.listings.get(benchmark_id)
            assert table == "leaderboard_model_settings"
            assert criterion.left.key == "custom_benchmark_id"
            assert selected == "id"
            return self.settings.get(benchmark_id)

        def add(self, row):
            """Stage the fake listing the writer built."""
            self.pending.append(row)
            self.added.append(row)
            state.events.append("add")

        async def flush(self):
            """Make staged fake listings visible to subsequent reads."""
            for row in self.pending:
                self.listings[row.benchmark_id] = UUID(int=100)
            self.pending.clear()
            state.events.append("flush")

    session = Session()
    real_listing = publishing.PublicBenchmark

    class FakeListing:
        """Expose real query columns while constructing no database row."""

        listing_id = real_listing.listing_id
        benchmark_id = real_listing.benchmark_id

        def __new__(cls, **values):
            """Return the production-shaped listing fields as a simple fake."""
            return SimpleNamespace(**values)

    async def load(
        actual_session,
        principal,
        benchmark_id,
        *,
        for_update=False,
        for_no_key_update=False,
    ):
        """Load the named benchmark and record the requested lock mode."""
        assert actual_session is session
        assert benchmark_id == BENCHMARK
        state.events.append(("load", principal.user_id, for_update, for_no_key_update))
        return benchmark

    async def lock(actual_session, benchmark_id):
        """Record the member-write lock before the benchmark is changed."""
        assert actual_session is session
        assert benchmark_id == BENCHMARK
        state.events.append(("lock", benchmark.visibility))

    async def approved(actual_session, benchmark_id, *, adding=()):
        """Refuse publication when this benchmark has an unapproved member."""
        assert actual_session is session
        assert benchmark_id == BENCHMARK
        assert not adding
        state.events.append("approved")
        if state.unapproved:
            raise CustomBenchmarkInvalid("security approval")

    async def changed(actual_session):
        """Record the benchmark state when publication changes are queued."""
        assert actual_session is session
        state.events.append(("changed", benchmark.visibility))

    async def queue(actual_session, benchmark_id):
        """Record the family refresh requested for this benchmark."""
        assert actual_session is session
        assert benchmark_id == BENCHMARK
        state.events.append("queue")

    async def end(actual_session, benchmark_id, *, mark_boards=False):
        """Record the campaign end request."""
        assert actual_session is session and benchmark_id == BENCHMARK
        assert mark_boards is True
        state.events.append("end")

    async def close_listing(actual_session, benchmark_id):
        """Remove this benchmark's fake public listing."""
        assert actual_session is session and benchmark_id == BENCHMARK
        session.listings.pop(benchmark_id, None)
        state.events.append("close-listing")

    async def close_pages(actual_session, benchmark_id):
        """Record closure of this benchmark's public page keys."""
        assert actual_session is session and benchmark_id == BENCHMARK
        state.events.append("close-pages")

    async def mark(actual_session, *, benchmarks, withdrawing):
        """Record campaign comparison marking for the selected benchmarks."""
        assert actual_session is session
        state.events.append(("mark", benchmarks, withdrawing))

    def rebuild(actual_session, targets, *, cause):
        """Record the rebuild target and its cause."""
        assert actual_session is session
        state.events.append(("rebuild", targets, cause))

    async def mark_scope(actual_session, benchmark_id):
        """Record publication-scope board marking before campaign locks."""
        assert actual_session is session and benchmark_id == BENCHMARK
        state.events.append("mark-scope")

    async def project_then_mark(actual_session, mark_cb, owners=()):
        """Record pre-lock score projection, then run the publication mark callback."""
        assert actual_session is session and list(owners) == [BENCHMARK]
        state.events.append("project")
        await mark_cb()

    monkeypatch.setattr(
        "ge_api.services.score_projection.project_then_mark", project_then_mark
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_publication_scope_boards", mark_scope
    )
    monkeypatch.setattr(publishing, "PublicBenchmark", FakeListing)
    monkeypatch.setattr(publishing, "load_owned", load)
    monkeypatch.setattr(publishing, "require_approved_members", approved)
    monkeypatch.setattr(publishing, "publication_changed", changed)
    monkeypatch.setattr(publishing, "close_listing", close_listing)
    monkeypatch.setattr(publishing, "close_benchmark_pages", close_pages)
    monkeypatch.setattr(publishing, "request_rebuilds", rebuild)
    monkeypatch.setattr(canonical_task_counts, "lock_benchmark_writes", lock)
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", queue)
    monkeypatch.setattr(campaigns, "end_benchmark_campaigns", end)
    monkeypatch.setattr(campaign_comparison, "mark_campaign_comparisons", mark)
    state.session = session
    return state


async def test_publication_requires_admin_and_repeated_state_is_a_noop(publisher):
    """A non-admin cannot publish or list, and an unchanged state does no work."""
    with pytest.raises(CustomBenchmarkNotFound):
        await publishing.set_published(
            publisher.session, OWNER, BENCHMARK, published=True
        )
    with pytest.raises(CustomBenchmarkNotFound):
        await publishing.set_listed(publisher.session, OWNER, BENCHMARK, listed=True)
    assert publisher.events == []

    assert (
        await publishing.set_published(
            publisher.session, ADMIN, BENCHMARK, published=False
        )
        is publisher.benchmark
    )
    publisher.benchmark.visibility = "public"
    assert (
        await publishing.set_published(
            publisher.session, ADMIN, BENCHMARK, published=True
        )
        is publisher.benchmark
    )
    assert publisher.events == [
        ("load", "operator", False, True),
        ("load", "operator", True, False),
    ]


async def test_publish_checks_approval_after_lock_then_marks_changed_state(publisher):
    """An unapproved member blocks publishing; an approved one marks affected rows."""
    publisher.unapproved = True
    with pytest.raises(CustomBenchmarkInvalid, match="security approval"):
        await publishing.set_published(
            publisher.session, ADMIN, BENCHMARK, published=True
        )
    assert publisher.benchmark.visibility == "private"
    assert publisher.events == [
        ("load", "operator", True, False),
        ("lock", "private"),
        "approved",
    ]

    publisher.unapproved = False
    publisher.events.clear()
    result = await publishing.set_published(
        publisher.session, ADMIN, BENCHMARK, published=True
    )
    assert result is publisher.benchmark
    assert result.visibility == "public"
    assert isinstance(result.published_at, datetime)
    assert result.published_by == "operator"
    assert publisher.events == [
        ("load", "operator", True, False),
        ("lock", "private"),
        "approved",
        ("changed", "public"),
        "queue",
        "flush",
        "project",
        "mark-scope",
        ("mark", {BENCHMARK}, True),
    ]


async def test_unpublish_closes_campaigns_listing_and_page_keys(publisher):
    """Unpublishing closes public surfaces before queuing refreshed families."""
    publisher.benchmark.visibility = "public"
    publisher.benchmark.published_at = object()
    publisher.benchmark.published_by = "operator"
    publisher.session.listings[BENCHMARK] = UUID(int=100)

    result = await publishing.set_published(
        publisher.session, ADMIN, BENCHMARK, published=False
    )

    assert result.visibility == "private"
    assert result.published_at is None
    assert result.published_by is None
    assert BENCHMARK not in publisher.session.listings
    assert publisher.events == [
        ("load", "operator", False, True),
        ("lock", "public"),
        "close-listing",
        "close-pages",
        ("changed", "private"),
        "queue",
        "flush",
        "end",
    ]


async def test_listing_requires_published_benchmark_and_model_setup(publisher):
    """A private benchmark or a missing model setup cannot be listed."""
    with pytest.raises(CustomBenchmarkConflict, match="publish this benchmark"):
        await publishing.set_listed(publisher.session, ADMIN, BENCHMARK, listed=True)
    publisher.benchmark.visibility = "public"
    with pytest.raises(CustomBenchmarkConflict, match="save its model groups"):
        await publishing.set_listed(publisher.session, ADMIN, BENCHMARK, listed=True)
    assert publisher.session.added == []
    assert not any(
        isinstance(event, tuple) and event[0] == "rebuild" for event in publisher.events
    )


async def test_listing_creates_once_and_refreshes_existing_listing(publisher):
    """The first listing records its setup; later requests only ask for refresh."""
    settings_id = UUID(int=50)
    publisher.benchmark.visibility = "public"
    publisher.session.settings[BENCHMARK] = settings_id

    await publishing.set_listed(publisher.session, ADMIN, BENCHMARK, listed=True)
    assert len(publisher.session.added) == 1
    added = publisher.session.added[0]
    assert (added.benchmark_id, added.settings_id, added.listed_by) == (
        BENCHMARK,
        settings_id,
        "operator",
    )
    assert publisher.events == [
        ("load", "operator", True, False),
        ("read", "public_benchmarks", BENCHMARK),
        ("read", "leaderboard_model_settings", BENCHMARK),
        "add",
        "flush",
        ("rebuild", [(publishing.LISTING, BENCHMARK)], "listing_publish"),
    ]

    publisher.events.clear()
    await publishing.set_listed(publisher.session, ADMIN, BENCHMARK, listed=True)
    assert len(publisher.session.added) == 1
    assert publisher.events == [
        ("load", "operator", True, False),
        ("read", "public_benchmarks", BENCHMARK),
        ("rebuild", [(publishing.LISTING, BENCHMARK)], "listing_publish"),
    ]


async def test_unlisting_closes_existing_listing_without_other_reads(publisher):
    """Unlist removes the public listing without creating or refreshing one."""
    publisher.session.listings[BENCHMARK] = UUID(int=100)

    await publishing.set_listed(publisher.session, ADMIN, BENCHMARK, listed=False)

    assert BENCHMARK not in publisher.session.listings
    assert publisher.events == [("load", "operator", True, False), "close-listing"]
