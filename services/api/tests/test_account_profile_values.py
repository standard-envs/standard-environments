"""The one profile-projection writer uses the API's completion rule, not SQL."""

from ge_api.services.account_profile import account_profile_columns


def test_a_name_of_non_breaking_spaces_is_incomplete() -> None:
    """Python strips NBSP; the one rule stays in Python."""
    values = account_profile_columns("\u00a0", "Lovelace", None, None, None)
    assert values["profile_complete"] is False


def test_a_name_with_a_format_character_is_incomplete() -> None:
    """The one rule refuses Unicode format characters, as the validator does."""
    values = account_profile_columns("Ada\u200b", "Lovelace", None, None, None)
    assert values["profile_complete"] is False


def test_a_valid_profile_is_complete() -> None:
    """Names and a normal LinkedIn link make the banner stop."""
    values = account_profile_columns(
        "Ada",
        "Lovelace",
        "ada",
        "https://www.linkedin.com/in/ada/?trk=x",
        None,
    )
    assert values["profile_complete"] is True
    assert values["first_name"] == "Ada"
