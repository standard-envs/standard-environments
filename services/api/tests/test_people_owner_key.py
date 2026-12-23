"""`audience:owner` follows `people_owner`, the check `require_owner` calls."""

from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.user_permissions import (
    OWNER_AUDIENCE_KEY,
    _role_keys,
    permission_sql,
)
from ge_core.ports.identity import Principal, Role, people_owner


def test_every_role_gets_the_owner_key_only_when_people_owner_allows_it() -> None:
    """Owner, dev (admin but not owner), and a member follow the one check."""
    for role in Role:
        principal = Principal(user_id="account", role=role)
        granted = OWNER_AUDIENCE_KEY in _role_keys(role)
        assert granted is people_owner(principal)
    owner = Principal(user_id="account", role=Role.ADMIN)
    dev = Principal(user_id="account", role=Role.DEV)
    member = Principal(user_id="account", role=Role.CONTRIBUTOR)
    assert people_owner(owner) and owner.is_admin
    assert dev.is_admin and not people_owner(dev)
    assert not member.is_admin and not people_owner(member)


def test_the_permission_function_names_the_owner_key_on_the_admin_branch_only() -> None:
    """Both operator roles have evidence access but only the owner reads People."""
    function = next(
        statement
        for statement in permission_sql()
        if statement.startswith("CREATE FUNCTION user_permission_keys")
    )
    for role in Role:
        principal = Principal(user_id="account", role=role)
        line = next(
            text for text in function.splitlines() if f"WHEN '{role.value}'" in text
        )
        assert (f"'{OWNER_AUDIENCE_KEY}'" in line) is people_owner(principal)
        assert (f"'{EVIDENCE_KEY}'" in line) is principal.is_admin
