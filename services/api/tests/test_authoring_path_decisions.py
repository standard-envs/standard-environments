"""Path, identity and rubric decisions that finish before a draft is saved."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from ge_api.db.tables import DraftRevision, TaskDraft
from ge_api.services import authoring
from ge_api.services.authoring import (
    MAX_MANIFEST_BYTES,
    MAX_TREE_ENTRIES,
    AuthoringStorageUnavailable,
    AuthoringValidationError,
    _batch_editable_path,
    _bounded_task_toml,
    _canonical_path,
    _decode_manifest_entries,
    _editable_path,
    _enforce_rewardkit_policy,
    _enforce_task_identity,
    _prune_empty_parent_directories,
    _reads_outright,
    _require_layered_storage,
    _snapshot,
    _validate_candidate_entries,
    _validate_secret_references,
    is_rubric_toml_path,
)
from ge_cli_core.secret_scan import MAX_TASK_TOML_BYTES
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest
from ge_core.ports.identity import Principal, Role

DIGEST = "sha256:" + "ab" * 32
WHEN = datetime(2026, 1, 2, tzinfo=UTC)
LATER = datetime(2026, 1, 3, tzinfo=UTC)


def _draft(**overrides: object) -> TaskDraft:
    """A draft with the columns the identity check and the snapshot read."""
    values: dict[str, object] = {
        "draft_id": UUID(int=1),
        "contributor_id": "author",
        "org": "acme",
        "name": "widget",
        "base_task_id": None,
        "forked_from_digest": None,
        "current_revision_id": UUID(int=2),
        "created_at": WHEN,
    }
    values.update(overrides)
    return TaskDraft(**values)


def _revision(**overrides: object) -> DraftRevision:
    """A revision whose timestamp the snapshot copies as updated_at."""
    values: dict[str, object] = {
        "revision_id": UUID(int=2),
        "draft_id": UUID(int=1),
        "sequence": 1,
        "manifest_digest": DIGEST,
        "harbor_digest": "sha256:" + "cd" * 32,
        "created_by": "author",
        "created_at": LATER,
    }
    values.update(overrides)
    return DraftRevision(**values)


def _file(path: str, *, directory: bool = False) -> LayerEntry:
    """One tree entry. A file carries a digest so it is not a directory."""
    if directory:
        return LayerEntry(path=path, directory=True)
    return LayerEntry(path=path, digest=DIGEST, size=1)


def _principal(user_id: str, role: Role) -> Principal:
    """A caller with one role and no extra capabilities."""
    return Principal(user_id=user_id, role=role)


class _Store:
    """An object that has every layered-storage method, or one fewer."""

    def __init__(self, *, missing: str | None = None) -> None:
        """Attach every capability except the one named missing."""
        for name in ("get_prefix", "put_bytes", "put_dir_layered", "materialise_dir"):
            if name != missing:
                setattr(self, name, self._noop)

    def _noop(self) -> None:
        """A capability the check only needs to be callable."""
        # Review note: _require_layered_storage only asks callable(), so this
        # signature is not the storage methods' signature.
        return None


def test_an_empty_bundle_path_is_refused() -> None:
    """A path has to name something."""
    with pytest.raises(AuthoringValidationError, match="non-empty"):
        _canonical_path("")


def test_a_backslash_bundle_path_is_refused() -> None:
    """A backslash is not a POSIX separator and is not a path character here."""
    with pytest.raises(AuthoringValidationError, match="non-empty POSIX"):
        _canonical_path("tests\\reward.toml")


def test_a_parent_directory_segment_is_refused() -> None:
    """`..` is refused even when it is the whole path."""
    with pytest.raises(AuthoringValidationError, match="unsafe noncanonical"):
        _canonical_path("..")


def test_an_absolute_bundle_path_is_refused() -> None:
    """An absolute path would leave the bundle."""
    with pytest.raises(AuthoringValidationError, match="unsafe noncanonical"):
        _canonical_path("/tmp/task.toml")


def test_a_path_longer_than_the_byte_cap_is_refused() -> None:
    """The whole path, not one component, is what the byte cap measures."""
    raw = "/".join(["ab"] * 400)
    assert len(raw.encode()) > 1024
    with pytest.raises(AuthoringValidationError, match="unsafe noncanonical"):
        _canonical_path(raw)


def test_a_path_component_longer_than_the_byte_cap_is_refused() -> None:
    """One component can pass the path cap and still be too long."""
    with pytest.raises(AuthoringValidationError, match="unsafe noncanonical"):
        _canonical_path("a" * 256)


def test_a_canonical_relative_path_is_kept() -> None:
    """A plain relative path comes back unchanged."""
    assert _canonical_path("tests/reward.toml") == "tests/reward.toml"


def test_task_toml_is_editable() -> None:
    """task.toml is an editable root, not an instruction path."""
    assert _editable_path("task.toml") == "task.toml"


def test_a_step_instruction_is_editable() -> None:
    """A single step's instruction.md is editable even though steps/ is not a root."""
    assert _editable_path("steps/one/instruction.md") == "steps/one/instruction.md"


def test_a_file_under_tests_is_editable() -> None:
    """tests/ is an editable directory, so a file inside it is a file."""
    assert _editable_path("tests/reward.toml") == "tests/reward.toml"


def test_a_path_outside_the_editable_roots_is_refused() -> None:
    """README.md is none of the editable roots, instructions or directories."""
    with pytest.raises(AuthoringValidationError, match="may edit"):
        _editable_path("README.md")


def test_an_editable_directory_is_not_a_file() -> None:
    """tests is a directory the editor keeps, not a file it writes."""
    with pytest.raises(AuthoringValidationError, match="is a directory"):
        _editable_path("tests")


def test_a_batch_keeps_task_toml_without_the_wider_path_rule() -> None:
    """The batch editor allows task.toml, which the wider rule does not."""
    assert _batch_editable_path("task.toml") == "task.toml"


def test_a_batch_path_the_wider_rule_refuses_is_a_validation_error() -> None:
    """A batch refusal is AuthoringValidationError, not the path error underneath."""
    with pytest.raises(AuthoringValidationError, match="not authorable"):
        _batch_editable_path("src/main.py")


def test_an_emptied_directory_is_removed_and_a_preserved_root_stays() -> None:
    """tests/a goes away with its last file. tests itself stays."""
    entries = [
        _file("tests", directory=True),
        _file("tests/a", directory=True),
    ]
    kept = _prune_empty_parent_directories(entries, {"tests/a/file"})
    assert {entry.path for entry in kept} == {"tests"}


def test_a_directory_that_still_holds_a_file_stays() -> None:
    """A sibling file means the parent directory is not empty."""
    entries = [
        _file("tests", directory=True),
        _file("tests/a", directory=True),
        _file("tests/a/other"),
    ]
    kept = _prune_empty_parent_directories(entries, {"tests/a/file"})
    assert {entry.path for entry in kept} == {"tests", "tests/a", "tests/a/other"}


def test_an_operator_reads_another_authors_draft() -> None:
    """An admin does not have to be the contributor."""
    assert _reads_outright(_principal("other", Role.ADMIN), "author") is True


def test_an_author_reads_their_own_draft() -> None:
    """The contributor reads the draft without being an admin."""
    assert _reads_outright(_principal("author", Role.CONTRIBUTOR), "author") is True


def test_another_contributor_does_not_read_the_draft_outright() -> None:
    """Someone else needs the base-task rule, which this check does not grant."""
    assert _reads_outright(_principal("other", Role.CONTRIBUTOR), "author") is False


def test_storage_missing_a_layered_capability_is_refused() -> None:
    """Each layered method is required, not only the first few."""
    for name in ("get_prefix", "put_bytes", "put_dir_layered", "materialise_dir"):
        with pytest.raises(AuthoringStorageUnavailable, match=name):
            _require_layered_storage(_Store(missing=name))


def test_storage_with_every_layered_capability_is_accepted() -> None:
    """A complete store is returned as the storage the rest of authoring uses."""
    store = _Store()
    assert _require_layered_storage(store) is store


def test_a_snapshot_takes_its_time_from_the_revision() -> None:
    """updated_at is when the revision was written, not when the draft was opened."""
    shot = _snapshot(_draft(), _revision())
    assert shot.updated_at == LATER
    assert shot.org == "acme"
    assert shot.harbor_digest == "sha256:" + "cd" * 32
    assert shot.current_revision_id == UUID(int=2)


def test_reward_toml_is_a_rubric_path() -> None:
    """tests/reward.toml is the rubric path with no dimension folder."""
    assert is_rubric_toml_path("tests/reward.toml") is True


def test_a_toml_four_segments_deep_is_a_rubric_path() -> None:
    """tests/<rubric>/<dimension>/<file>.toml is four segments, one rubric file."""
    assert is_rubric_toml_path("tests/rubric/dim/score.toml") is True


def test_a_toml_outside_tests_is_not_a_rubric_path() -> None:
    """A toml that is not under tests/ is not a rubric."""
    assert is_rubric_toml_path("solution/reward.toml") is False


def test_a_hidden_dimension_folder_is_not_a_rubric_path() -> None:
    """A folder whose name starts with a dot is not a dimension."""
    assert is_rubric_toml_path("tests/.hidden/score.toml") is False


def test_a_canonical_rubric_with_no_sibling_toml_is_allowed() -> None:
    """One toml in a dimension folder is the policy."""
    _enforce_rewardkit_policy((_file("tests/dim/score.toml"),), "tests/dim/score.toml")


def test_a_toml_rewardkit_does_not_read_is_refused() -> None:
    """tests/other.toml is not a rubric path, so the editor refuses it."""
    with pytest.raises(AuthoringValidationError, match="allows tests/reward.toml"):
        _enforce_rewardkit_policy((_file("tests/other.toml"),), "tests/other.toml")


def test_a_second_toml_in_a_dimension_folder_is_refused() -> None:
    """One folder holds one toml. A sibling makes the layout ambiguous."""
    entries = (_file("tests/dim/a.toml"), _file("tests/dim/b.toml"))
    with pytest.raises(AuthoringValidationError, match="one TOML"):
        _enforce_rewardkit_policy(entries, "tests/dim/a.toml")


def test_a_path_outside_the_rubric_policy_is_left_alone() -> None:
    """A toml outside tests, or a non-toml under tests, is not a rubric layout."""
    # Review note: an empty entries list still refuses solution/reward.toml
    # once the early return is gone, because that path is not a rubric.
    # The killed mutation is that return, not a sibling search.
    _enforce_rewardkit_policy((), "solution/reward.toml")
    _enforce_rewardkit_policy((), "tests/a.py")


def test_a_task_toml_past_the_byte_cap_is_refused() -> None:
    """The size bound is the refusal, before any parse."""
    with pytest.raises(AuthoringValidationError, match="task.toml is past"):
        _bounded_task_toml(b"x" * (MAX_TASK_TOML_BYTES + 1))


def test_a_task_toml_that_renames_the_draft_is_refused() -> None:
    """[task].name has to stay the draft's org/name."""
    data = b'[task]\nname = "acme/other"\n'
    with pytest.raises(AuthoringValidationError, match="must remain"):
        _enforce_task_identity(data, _draft())


def test_a_task_toml_that_does_not_parse_is_refused() -> None:
    """Invalid TOML is refused before the name is compared."""
    with pytest.raises(AuthoringValidationError, match="valid UTF-8 TOML"):
        _enforce_task_identity(b"[task]\nname = ", _draft())


def test_a_task_toml_that_keeps_the_draft_name_is_accepted() -> None:
    """The draft's own name is the identity the file must keep."""
    _enforce_task_identity(b'[task]\nname = "acme/widget"\n', _draft())


def test_a_huge_task_toml_is_refused_before_it_is_parsed() -> None:
    """_enforce_task_identity asks the size bound first."""
    with pytest.raises(AuthoringValidationError, match="task.toml is past"):
        _enforce_task_identity(b"x" * (MAX_TASK_TOML_BYTES + 1), _draft())


def test_a_manifest_past_the_byte_cap_is_refused() -> None:
    """The manifest cap is the refusal, before the digest or the decode."""
    raw = b"x" * (MAX_MANIFEST_BYTES + 1)
    with pytest.raises(AuthoringValidationError, match="exceeds 16 MiB"):
        _decode_manifest_entries(raw, digest_bytes(raw))


def test_a_manifest_whose_digest_does_not_match_is_refused() -> None:
    """The bytes have to be the object the digest names."""
    raw = encode_layer_manifest([_file("task.toml")])
    with pytest.raises(AuthoringValidationError, match="does not match"):
        _decode_manifest_entries(raw, DIGEST)


def test_a_manifest_that_is_not_a_layer_manifest_is_refused() -> None:
    """A digest match is not enough when the bytes are not a layer manifest."""
    raw = b"not-json"
    with pytest.raises(AuthoringValidationError, match="not UTF-8 JSON"):
        _decode_manifest_entries(raw, digest_bytes(raw))


def test_a_matching_manifest_returns_its_entries() -> None:
    """The decoded entry is the file the manifest named."""
    raw = encode_layer_manifest([_file("task.toml")])
    entries = _decode_manifest_entries(raw, digest_bytes(raw))
    assert [entry.path for entry in entries] == ["task.toml"]


def test_a_manifest_with_too_many_entries_is_refused(monkeypatch) -> None:
    """The decode cap is the entry count, after the digest has matched."""
    monkeypatch.setattr(authoring, "MAX_TREE_ENTRIES", 2)
    decoded = []
    decode = authoring.decode_layer_manifest

    def record_decode(raw):
        """Record the supplied bytes and preserve the real decoder's behavior."""
        decoded.append(raw)
        return decode(raw)

    monkeypatch.setattr(authoring, "decode_layer_manifest", record_decode)
    at_limit = encode_layer_manifest([_file("f0"), _file("f1")])
    assert len(_decode_manifest_entries(at_limit, digest_bytes(at_limit))) == 2
    raw = encode_layer_manifest([_file("f0"), _file("f1"), _file("f2")])
    with pytest.raises(AuthoringValidationError, match="too many entries"):
        _decode_manifest_entries(raw, digest_bytes(raw))
    assert decoded == [at_limit, raw]


def test_a_secret_like_env_key_nested_in_a_list_is_refused() -> None:
    """The scan walks lists. A token buried in a step is still a secret key."""
    value = {"steps": [{"env": {"API_TOKEN": "real"}}]}
    with pytest.raises(AuthoringValidationError, match="API_TOKEN"):
        _validate_secret_references(value)


def test_an_empty_env_reference_is_not_a_secret_value() -> None:
    """${NAME:-} is the allowed form of a secret-like key."""
    _validate_secret_references({"env": {"API_TOKEN": "${API_TOKEN:-}"}})


def test_an_ordinary_env_key_may_hold_a_value() -> None:
    """A key that is not secret-like is not the secret rule."""
    _validate_secret_references({"env": {"NAME": "widget"}})


def test_a_duplicate_bundle_path_is_refused() -> None:
    """Two entries cannot claim one path."""
    with pytest.raises(AuthoringValidationError, match="duplicate bundle path"):
        _validate_candidate_entries([_file("tests/a"), _file("tests/a")])


def test_case_colliding_bundle_paths_are_refused() -> None:
    """tests/A and tests/a are one path on a case-folding filesystem."""
    with pytest.raises(AuthoringValidationError, match="case-colliding"):
        _validate_candidate_entries([_file("tests/A"), _file("tests/a")])


def test_a_file_nested_under_a_file_is_refused() -> None:
    """A path cannot be both a file and a parent of another entry."""
    with pytest.raises(AuthoringValidationError, match="nested below"):
        _validate_candidate_entries([_file("tests/a"), _file("tests/a/b")])


def test_a_file_under_a_directory_is_accepted() -> None:
    """A directory may hold a file. That is not a nested-file collision."""
    _validate_candidate_entries([_file("tests", directory=True), _file("tests/a")])


def test_a_tree_with_too_many_entries_is_refused() -> None:
    """The tree cap is the entry count, whatever the paths are."""
    entries = [_file(f"tests/f{index}") for index in range(MAX_TREE_ENTRIES + 1)]
    with pytest.raises(AuthoringValidationError, match="too many entries"):
        _validate_candidate_entries(entries)
