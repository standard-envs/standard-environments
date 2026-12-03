"""`lock_order.held_owners` names the owners whose lock this transaction took, so a
drain adds only the holders it locked to the totals it rewrites."""

from uuid import uuid4

from sqlalchemy.orm import Session

from ge_api.services import lock_order


def test_only_owners_this_transaction_locked_are_held():
    """An owner locked in this transaction is held; another owner, or one a finished
    transaction locked, is not."""
    mine, other = uuid4(), uuid4()
    session = Session()
    with session.begin():
        lock_order.reach(session, "owners", lock_order._owner_key(mine))
        assert lock_order.held_owners(session, [mine, other]) == {mine}
    with session.begin():
        assert lock_order.held_owners(session, [mine]) == set()


def test_a_family_lock_holds_no_owner():
    """A lock of another stage under the same key text names no owner."""
    owner = uuid4()
    session = Session()
    with session.begin():
        lock_order.reach(session, "families", lock_order._owner_key(owner))
        assert lock_order.held_owners(session, [owner]) == set()
