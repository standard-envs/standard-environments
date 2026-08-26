"""The Harbor pin, in both shapes it is allowed to take (tickets 002, 125).

`==` was the only shape until the agy patches -- a rewritten `antigravity-cli`
adapter and rewardkit's `agy` judge backend -- landed in a fork nobody has
released. A git pin at an exact commit is what carries them, and ticket 125
called out ahead of time that `pinned_harbor_version()` would refuse to read
one and take `ge doctor` and 002's drift check offline with it.

The invariant survives the change of shape: exactly one declared pin, and it
names one immutable thing. A commit is a *stricter* pin than a version -- a
release can be yanked and re-uploaded under the same number, a SHA cannot -- so
this widens what rule 1 accepts without weakening it. A branch or a tag is the
thing that would weaken it, and is refused by name.
"""

from __future__ import annotations

import pytest

from ge_core.harbor import pin as pin_module
from ge_core.harbor.pin import (
    HarborPin,
    PinUnreadable,
    harbor_pin,
    pinned_harbor_version,
)

_SHA = "a0d8bd286d9541694fec0fb1e5e5da8969ace0c2"
_FORK = "https://github.com/davidbzyk/harbor-patches"


def _declaring(requirement: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pin_module, "requires", lambda _distribution: [requirement])


# --- the version shape -------------------------------------------------------


@pytest.mark.parametrize(
    ("requirement", "expected"),
    [
        ("harbor==0.21.0; extra == 'harbor'", "0.21.0"),
        ('harbor==0.21.0; extra=="harbor"', "0.21.0"),
        ("Harbor == 0.21.0 ; extra  ==  'Harbor'", "0.21.0"),
    ],
)
def test_a_version_pin_still_reads_as_it_always_did(
    monkeypatch: pytest.MonkeyPatch, requirement: str, expected: str
) -> None:
    _declaring(requirement, monkeypatch)
    pin = harbor_pin()
    assert pin == HarborPin(kind="version", version=expected, url=None, commit=None)
    assert pinned_harbor_version() == expected


def test_a_range_is_still_refused() -> None:
    for spec in ("harbor>=0.21.0", "harbor~=0.21", "harbor<1.0,>=0.21"):
        with pytest.raises(PinUnreadable, match="exact"):
            HarborPin.parse(spec)


# --- the git shape -----------------------------------------------------------


def test_a_git_pin_reads_as_a_url_and_an_exact_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declaring(f"harbor @ git+{_FORK}@{_SHA} ; extra == 'harbor'", monkeypatch)
    assert harbor_pin() == HarborPin(kind="git", version=None, url=_FORK, commit=_SHA)


@pytest.mark.parametrize(
    "requirement",
    [
        f"harbor@git+{_FORK}@{_SHA}",
        f"harbor  @  git+{_FORK}@{_SHA}",
        f"harbor @ git+{_FORK}.git@{_SHA}",
        f"harbor @ git+{_FORK}@{_SHA}#subdirectory=src",
        f"harbor @ git+ssh://git@github.com/davidbzyk/harbor-patches@{_SHA}",
        f"HARBOR @ GIT+{_FORK}@{_SHA.upper()}",
    ],
)
def test_git_pin_parsing_tolerates_the_spellings_metadata_produces(
    requirement: str,
) -> None:
    """`Requires-Dist` normalises inconsistently across build backends.

    Every form here names the same commit, so every form has to read as the
    same pin -- including the uppercase SHA, which is the same object.
    """
    pin = HarborPin.parse(requirement)
    assert pin.kind == "git"
    assert pin.commit == _SHA


def test_git_pin_is_exact() -> None:
    """A branch or tag in place of a SHA is refused -- a branch is a range.

    Ticket 125's named acceptance. This is the whole reason the git shape is
    allowed at all: `@main` resolves to a different tree every time somebody
    pushes, which is the package-hijack surface rule 1 exists to close, and it
    would do it while *looking* like a pin.
    """
    for ref in ("main", "fix/antigravity-adapter-and-agy-judge", "v0.21.0", "HEAD"):
        with pytest.raises(PinUnreadable, match="exact 40-character commit"):
            HarborPin.parse(f"harbor @ git+{_FORK}@{ref}")


def test_a_git_url_with_no_ref_at_all_is_refused() -> None:
    """No ref is the worst case: it silently means the default branch."""
    with pytest.raises(PinUnreadable, match="exact 40-character commit"):
        HarborPin.parse(f"harbor @ git+{_FORK}")


def test_an_abbreviated_sha_is_refused() -> None:
    """Seven hex characters collide; forty do not, and uv writes forty."""
    with pytest.raises(PinUnreadable, match="exact 40-character commit"):
        HarborPin.parse(f"harbor @ git+{_FORK}@a0d8bd2")


def test_a_non_git_direct_reference_is_refused() -> None:
    """A URL to a wheel or an sdist names a file that can be replaced."""
    with pytest.raises(PinUnreadable, match="git"):
        HarborPin.parse("harbor @ https://example.invalid/harbor-0.21.0.whl")


# --- what the rest of the platform asks the pin ------------------------------


def test_pinned_harbor_version_answers_from_the_installed_fork(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A git-pinned Harbor still has an upstream version, and callers need it.

    `harbor_version` goes into every scaffolded task's `task.toml` and has to
    be a version string Harbor itself understands; a SHA there would be a
    field full of the wrong kind of value. For a `==` pin the declaration is
    authoritative. For a git pin the *commit* is the declaration -- stricter,
    and the version that commit builds is a property of the commit, which the
    installed distribution reports.
    """
    _declaring(f"harbor @ git+{_FORK}@{_SHA} ; extra == 'harbor'", monkeypatch)
    monkeypatch.setattr(pin_module, "_installed_harbor_version", lambda: "0.21.0")
    assert pinned_harbor_version() == "0.21.0"


def test_the_version_cannot_be_invented_when_harbor_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declaring(f"harbor @ git+{_FORK}@{_SHA} ; extra == 'harbor'", monkeypatch)

    def absent() -> str:
        raise PinUnreadable("harbor is not installed")

    monkeypatch.setattr(pin_module, "_installed_harbor_version", absent)
    with pytest.raises(PinUnreadable):
        pinned_harbor_version()


def test_identity_says_which_shape_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ge doctor` prints this, so it has to be readable by a person."""
    assert HarborPin.parse("harbor==0.21.0").identity == "harbor==0.21.0"
    identity = HarborPin.parse(f"harbor @ git+{_FORK}@{_SHA}").identity
    assert identity == f"{_FORK}@{_SHA}"


def test_a_missing_extra_still_says_the_pin_has_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declaring("httpx==0.28.1", monkeypatch)
    with pytest.raises(PinUnreadable, match="no `harbor` requirement"):
        harbor_pin()


# --- against the real declaration --------------------------------------------


def test_the_declared_pin_is_the_one_this_checkout_installed() -> None:
    """The drift check, restated for a git pin (002's grep-uniqueness rule).

    Version equality was the check while the pin was a version. It cannot be
    now: a fork's `harbor.__version__` still reads `0.21.0`, so comparing it
    to the base would pass while running an arbitrary tree. PEP 610's
    `direct_url.json` records the commit uv actually resolved, which is the
    same fact the declaration names -- and a stronger one.
    """
    harbor = pytest.importorskip("harbor", reason="harbor extra not installed")
    del harbor
    pin = harbor_pin()
    if pin.kind == "version":
        from importlib.metadata import version

        assert version("harbor") == pin.version
        return
    assert pin_module.installed_harbor_commit() == pin.commit


# --- the extra carries more than one distribution ---------------------------


def test_the_pin_is_selected_by_name_not_by_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`Requires-Dist` order is a build-backend detail, not a contract.

    The extra also pins `harbor-rewardkit`, where `agy`'s judge backend lives.
    Taking the first entry under the marker worked only while `harbor` sorted
    first, and `harbor-rewardkit @ ...` does not even parse as a harbor pin.
    """
    monkeypatch.setattr(
        pin_module,
        "requires",
        lambda _d: [
            f"harbor-rewardkit @ git+{_FORK}@{_SHA}"
            "#subdirectory=packages/rewardkit ; extra == 'harbor'",
            f"harbor @ git+{_FORK}@{_SHA} ; extra == 'harbor'",
        ],
    )
    assert harbor_pin().commit == _SHA


def test_a_companion_pinned_to_a_different_commit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Half a fork is not a pin.

    An agent adapter from one tree and a judge from another is two Harbors in
    one run, and it would surface as a judge that grades differently rather
    than as anything resembling a version problem.
    """
    other = "b" * 40
    monkeypatch.setattr(
        pin_module,
        "requires",
        lambda _d: [
            f"harbor @ git+{_FORK}@{_SHA} ; extra == 'harbor'",
            f"harbor-rewardkit @ git+{_FORK}@{other}"
            "#subdirectory=packages/rewardkit ; extra == 'harbor'",
        ],
    )
    with pytest.raises(PinUnreadable, match="one fork commit"):
        harbor_pin()


def test_a_companion_must_be_exact_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        pin_module,
        "requires",
        lambda _d: [
            f"harbor @ git+{_FORK}@{_SHA} ; extra == 'harbor'",
            f"harbor-rewardkit @ git+{_FORK}@main ; extra == 'harbor'",
        ],
    )
    with pytest.raises(PinUnreadable, match="exact 40-character commit"):
        harbor_pin()


def test_the_agy_judge_backend_is_actually_installed() -> None:
    """The reason the second pin exists, asserted against the live registry.

    Harbor declares `harbor-rewardkit` as a workspace source, which applies
    only inside Harbor's own repo -- so installing `harbor` from git brought
    the agent adapter and left the judge behind, and `known_agents()` still
    answered `codex, claude-code`. Nothing about the harbor pin alone would
    have said so.
    """
    agents = pytest.importorskip(
        "rewardkit.agents", reason="harbor extra not installed"
    )
    assert "agy" in agents.known_agents()
    backend = agents.get_agent("agy")
    assert backend.cli_name == "agy"
