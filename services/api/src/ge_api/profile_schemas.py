"""Profile wire shapes: what an account types in, reads back, and shows by name."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    ValidationError,
    computed_field,
    field_validator,
)
from pydantic_core import PydanticCustomError

from ge_core.ports.identity import Role

_NAME_LIMIT = 80
#: The format characters a name may hold: the joiners Persian and Indic names use.
_NAME_JOINERS = frozenset({"\u200c", "\u200d"})
_URL_LIMIT = 2048
_GITHUB_PREFIX = "https://github.com/"
#: GitHub's own rule: 1-39 letters, digits or hyphens, no hyphen at either end.
_GITHUB_USERNAME = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"


def _unprintable(char: str) -> bool:
    """A control, format (bidi overrides too), unassigned or line-break character."""
    category = unicodedata.category(char)
    return category.startswith("C") or category in ("Zl", "Zp")


def _refuse(message: str) -> PydanticCustomError:
    """A field refusal whose message the form shows beside that field as written."""
    return PydanticCustomError("profile_field", message)


def _typed(value: str | None) -> str | None:
    """What the user typed, trimmed; an empty field is a cleared one."""
    return (value or "").strip() or None


def _https_host(value: str, what: str) -> tuple[str, str]:
    """The host and path of an `https` link with no sign-in part, else a refusal."""
    if len(value) > _URL_LIMIT:
        raise _refuse(f"{what} must be at most {_URL_LIMIT} characters")
    # A browser reads `\` as `/` and drops tabs and newlines; `urlsplit` does not.
    if "\\" in value or any(unicodedata.category(char) == "Cc" for char in value):
        raise _refuse(f"{what} cannot contain backslashes or control characters")
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
    except ValueError:
        host = ""
    else:
        if parts.scheme != "https" or parts.username or parts.password:
            host = ""
    if not host:
        raise _refuse(f"{what} must be a link that starts with https://")
    return host.lower(), parts.path


def normalize_profile_name(value: str | None) -> str:
    """Trim and validate a name shared by profile saves and profile recovery."""
    name = _typed(value)
    if name is None:
        raise _refuse("Enter your name")
    if len(name) > _NAME_LIMIT:
        raise _refuse(f"A name must be at most {_NAME_LIMIT} characters")
    letters = [char for char in name if char not in _NAME_JOINERS]
    if not letters or any(_unprintable(char) for char in letters):
        raise _refuse("A name cannot contain line breaks or control characters")
    return name


class OnboardingAnswers(BaseModel):
    """An explicit first submission, including a pair of skipped questions."""

    building: str | None = None
    heard_about: str | None = None

    @field_validator("building", "heard_about")
    @classmethod
    def _answer(cls, value: str | None) -> str | None:
        """Trim answers and reject null bytes that PostgreSQL text cannot store."""
        # Review #5058: the first submission consumes the prompt for this account.
        # No measured incident justifies an answer or route limit under Code rule 12.
        if value and "\x00" in value:
            raise _refuse("An answer cannot contain a null character")
        return _typed(value)


class ProfileWrite(BaseModel):
    """Required names, optional profile links and optional first sign-in answers."""

    first_name: str
    last_name: str
    github_username: str | None = None
    linkedin_url: str | None = None
    website_url: str | None = None
    onboarding: OnboardingAnswers | None = None

    @field_validator("first_name", "last_name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        """Trimmed, at most 80 characters, with no line break or control character."""
        return normalize_profile_name(value)

    @field_validator("github_username")
    @classmethod
    def _github(cls, value: str | None) -> str | None:
        """A bare username, or the one named by a `https://github.com/` link."""
        typed = _typed(value)
        if typed is None:
            return None
        username = typed.removeprefix(_GITHUB_PREFIX).rstrip("/")
        if not re.fullmatch(_GITHUB_USERNAME, username):
            raise _refuse(
                "Enter a GitHub username or a https://github.com/<username> link"
            )
        return username

    @field_validator("linkedin_url")
    @classmethod
    def _linkedin(cls, value: str | None) -> str | None:
        """An `https` link to a profile under `/in/` on a LinkedIn host, or none."""
        typed = _typed(value)
        if typed is None:
            return None
        host, path = _https_host(typed, "LinkedIn")
        on_linkedin = host == "linkedin.com" or host.endswith(".linkedin.com")
        if not on_linkedin or not re.fullmatch(r"/in/[^/]+/?", path):
            raise _refuse("Enter a https://www.linkedin.com/in/<name> link")
        return typed

    @field_validator("website_url")
    @classmethod
    def _website(cls, value: str | None) -> str | None:
        """Any `https` link with a host."""
        typed = _typed(value)
        if typed is None:
            return None
        _https_host(typed, "Website")
        return typed


def profile_complete(
    first_name: str | None, last_name: str | None, linkedin_url: str | None
) -> bool:
    """Apply save validation to an existing account's required fields."""
    try:
        ProfileWrite.model_validate(
            {
                "first_name": first_name,
                "last_name": last_name,
                "linkedin_url": linkedin_url,
            }
        )
    except ValidationError:
        return False
    return True


class ProfileRead(BaseModel):
    """An account's own profile, with the name others see, its email and its role."""

    model_config = ConfigDict(from_attributes=True)

    first_name: str | None
    last_name: str | None
    github_username: str | None
    linkedin_url: str | None
    website_url: str | None
    building: str | None
    heard_about: str | None
    onboarding_pending: bool | None
    display_name: str | None
    email: str | None
    role: Role

    @computed_field  # type: ignore[prop-decorator]
    @property
    def profile_complete(self) -> bool:
        """Whether the account may contribute: it has a first and last name."""
        return profile_complete(self.first_name, self.last_name, self.linkedin_url)


class PersonNameRead(BaseModel):
    """What any member may read about an account: its name and its role."""

    user_id: str
    name: str | None
    role: Role
