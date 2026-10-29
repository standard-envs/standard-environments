"""Dockerfile dependency work budgets and argument resolution."""

import pytest
from test_image_sources import source_task


def test_dependency_work_budget_refuses_before_unbounded_stage_list(monkeypatch):
    """Check that dependency work budget refuses before unbounded stage list."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 3, raising=False)
    with pytest.raises(ValueError, match="image.*budget"):
        sources.dockerfile_dependencies("FROM a\nFROM b\nFROM c\nFROM d\n", {})


def test_dependency_reference_byte_budget_checks_substitution(monkeypatch):
    """Check that dependency reference byte budget checks substitution."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 8)
    with pytest.raises(sources.ImageReferenceBudgetError, match="byte budget"):
        sources.dockerfile_dependencies("ARG BASE\nFROM $BASE\n", {"BASE": "x" * 9})


def test_dependency_candidate_bytes_are_charged_before_appending(monkeypatch):
    """Check that dependency candidate bytes are charged before appending."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", 5)
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        sources.dockerfile_dependencies("FROM abc\nFROM def\n", {})


def test_dependency_candidate_bytes_include_reachable_copy(monkeypatch):
    """Count a reachable base and COPY source against the shared byte limit."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", 5)
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        sources.dockerfile_dependencies("FROM abc\nCOPY --from=def /x /x\n", {})


def test_dependency_candidate_bytes_include_selected_expansion(monkeypatch):
    """Count the selected expanded base before materializing it."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", 10)
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        sources.dockerfile_dependencies("ARG BASE=alpine\nFROM $BASE\n", {})


def test_candidate_byte_budget_accepts_exact_cap_and_refuses_next_byte(monkeypatch):
    """Count UTF-8 bytes across candidates, including the inclusive cap."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", 5)
    budget = sources.ImageWorkBudget()
    budget.candidate("é")  # Two UTF-8 bytes.
    budget.candidate("abc")  # Three UTF-8 bytes; total is exactly five.
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        budget.candidate("x")


@pytest.mark.parametrize(("base", "exact_cap"), [("abc", 6), ("é", 4)])
def test_dependency_candidate_byte_budget_accepts_exact_cap(
    monkeypatch, base, exact_cap
):
    """Accept the scanned and expanded base at the cap; refuse one byte less."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", exact_cap)
    assert sources.dockerfile_dependencies(f"FROM {base}\n", {}) == (base,)
    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", exact_cap - 1)
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        sources.dockerfile_dependencies(f"FROM {base}\n", {})


def test_unused_arg_defaults_do_not_expand_and_accumulate():
    """Small unused references do not retain hundreds of copies of a large arg."""
    import gc
    import tracemalloc

    from ge_core.harbor.image_sources import dockerfile_dependencies

    seed = "a" * 4000
    text = (
        f"ARG SEED={seed}\n"
        + "".join(f"ARG X{n}=$SEED\n" for n in range(200))
        + "FROM alpine:3\n"
    )
    gc.collect()
    tracemalloc.start()
    try:
        assert dockerfile_dependencies(text, {}) == ("alpine:3",)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 500_000


def test_large_selected_arg_default_cannot_fall_back(monkeypatch):
    """An oversized expanded base must raise the typed budget refusal."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 8)
    with pytest.raises(sources.ImageReferenceBudgetError, match="byte budget"):
        sources.dockerfile_dependencies(
            "ARG SEED=123456789\nARG BASE=$SEED\nFROM $BASE\n",
            {},
            unset_args=frozenset({"BASE"}),
        )


def test_large_unused_arg_default_is_allowed(monkeypatch):
    """Large defaults that never select an image do not consume ref budgets."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 12)
    assert sources.dockerfile_dependencies(
        "ARG SEED=12345678901234567890\nARG UNUSED=$SEED\nFROM alpine:3\n", {}
    ) == ("alpine:3",)


def test_long_arg_chain_resolves_without_python_recursion():
    """Resolve earlier declared defaults with an iterative walk."""
    from ge_core.harbor.image_sources import dockerfile_dependencies

    text = "ARG X0=alpine:3\n" + "".join(
        f"ARG X{n}=$X{n - 1}\n" for n in range(1, 1200)
    )
    assert dockerfile_dependencies(text + "FROM $X1199\n", {}) == ("alpine:3",)


def test_unselected_oversized_arg_default_is_not_expanded(monkeypatch):
    """A large base in an unreachable stage is not resolved."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 12)
    text = (
        "ARG SEED=12345678901234567890\nARG BASE=$SEED\n"
        "FROM $BASE AS unused\nFROM alpine:3 AS final\n"
    )
    assert sources.dockerfile_dependencies(text, {}) == ("alpine:3",)


def test_arg_default_does_not_reference_a_later_declaration():
    """A default cannot borrow a Dockerfile argument declared afterward."""
    import ge_core.harbor.image_sources as sources

    text = "ARG BASE=$LATER\nARG LATER=alpine:3\nFROM $BASE\n"
    with pytest.raises(sources.UnresolvedComposeBuildArgument, match="no value"):
        sources.dockerfile_dependencies(text, {}, unset_args=frozenset({"BASE"}))


def test_source_budget_counts_bases_and_external_images(tmp_path, monkeypatch):
    """Check that source budget counts bases and external images."""
    import ge_core.harbor.image_sources as sources

    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  extra:\n    image: external:1\n"
    )
    monkeypatch.setattr(sources, "MAX_IMAGE_REFS", 1)
    with pytest.raises(sources.ImageReferenceBudgetError, match="count budget"):
        sources.inspect_image_sources(tmp_path)


def test_dependency_token_budget_precedes_large_word_or_mount_lists(monkeypatch):
    """Check that dependency token budget precedes large word or mount lists."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 12)
    for body in (
        "RUN " + "x " * 20,
        "RUN --mount=" + "," * 20 + " true",
        "RUN [" + ",".join(['"x"'] * 20) + "]",
    ):
        with pytest.raises(sources.ImageReferenceBudgetError, match="work budget"):
            sources.dockerfile_dependencies("FROM alpine\n" + body, {})


def test_standalone_dockerfile_iterator_bounds_json_tokens(monkeypatch):
    """Bound compact JSON even without an enclosing task budget."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 12)
    body = "RUN [" + ",".join(['"x"'] * 20) + "]"
    with pytest.raises(sources.ImageReferenceBudgetError, match="work budget"):
        list(sources.dockerfile_instructions("FROM alpine\n" + body))


def test_shared_from_scanner_preserves_heredoc_fallback_and_budget(monkeypatch):
    """Use the same bounded scanner for valid and malformed Dockerfiles."""
    import ge_core.harbor.image_sources as sources

    assert [
        m.group(1)
        for m in sources.dockerfile_from_instructions(
            "FROM base:1\nRUN <<EOF\nFROM ignored:1\nEOF\n"
        )
    ] == ["base:1"]
    assert sources.dockerfile_bases("FROM first:1\nRUN <<EOF\n") == ("first:1",)
    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 2)
    with pytest.raises(sources.ImageReferenceBudgetError, match="work budget"):
        sources.dockerfile_bases("FROM a\nFROM b\nFROM c\n")


def test_public_candidate_charge_shares_budget_and_standalone_byte_limit(monkeypatch):
    """Charge within a task context and reject oversized standalone candidates."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 2)
    with sources.image_work_budget():
        sources.charge_image_candidate("a")
        sources.charge_image_candidate("b")
        with pytest.raises(sources.ImageReferenceBudgetError, match="work budget"):
            sources.charge_image_candidate("c")
    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 3)
    with pytest.raises(sources.ImageReferenceBudgetError, match="byte budget"):
        sources.charge_image_candidate("long")
