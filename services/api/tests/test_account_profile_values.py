"""The one profile-projection writer uses the API's completion rule, not SQL."""

from ge_api.services.account_profile import (
    account_profile_values,
)


def test_a_name_of_non_breaking_spaces_is_incomplete() -> None:
    """Python strips NBSP; the one rule stays in Python."""
    values = account_profile_values(
        first_name="\u00a0",
        last_name="Lovelace",
        github_username=None,
        linkedin_url=None,
        website_url=None,
    )
    assert values["profile_complete"] is False


def test_a_name_with_a_format_character_is_incomplete() -> None:
    """The one rule refuses Unicode format characters, as the validator does."""
    values = account_profile_values(
        first_name="Ada\u200b",
        last_name="Lovelace",
        github_username=None,
        linkedin_url=None,
        website_url=None,
    )
    assert values["profile_complete"] is False


def test_a_valid_profile_is_complete() -> None:
    """Names and a normal LinkedIn link make the banner stop."""
    values = account_profile_values(
        first_name="Ada",
        last_name="Lovelace",
        github_username="ada",
        linkedin_url="https://www.linkedin.com/in/ada/?trk=x",
        website_url=None,
    )
    assert values["profile_complete"] is True
    assert values["first_name"] == "Ada"


def test_a_partial_write_names_only_its_columns() -> None:
    """A WorkOS name adoption must not null the links it did not name."""
    values = account_profile_values(
        first_name="Ada", last_name="Lovelace", linkedin_url=None
    )
    assert set(values) == {
        "first_name",
        "last_name",
        "linkedin_url",
        "profile_complete",
    }
    assert values["profile_complete"] is True


def test_a_partial_write_without_linkedin_leaves_completion_to_the_stored_row() -> None:
    """Completion needs all three inputs; a names-only partial keeps the stored flag."""
    values = account_profile_values(first_name="Ada", last_name="Lovelace")
    assert "profile_complete" not in values
