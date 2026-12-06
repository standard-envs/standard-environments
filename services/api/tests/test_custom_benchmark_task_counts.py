"""The removed custom benchmark counts route stays absent."""

from ge_api.routers.custom_benchmarks import router


def test_custom_benchmark_counts_post_is_no_longer_exposed() -> None:
    """The custom Tasks tab no longer needs a public per-page counts POST."""
    assert not any(
        route.path.endswith("/tasks/counts") and "POST" in route.methods
        for route in router.routes
    )
