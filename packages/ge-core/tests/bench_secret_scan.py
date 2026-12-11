"""Opt-in throughput check.
Run: uv run pytest packages/ge-core/tests/bench_secret_scan.py
"""

import time

from secret_scan_support import PLATFORM

from ge_cli_core import secret_scan


def test_clean_input_scan_avoids_a_full_pass_per_shape() -> None:
    """Scan a clean file faster than separate shape searches."""
    text = "ordinary retained execution evidence and task instructions\n" * 100_000

    def elapsed(scan) -> float:
        """Use the fastest of three samples to reduce scheduling noise."""
        samples = []
        for _ in range(3):
            started = time.perf_counter()
            assert not scan()
            samples.append(time.perf_counter() - started)
        return min(samples)

    reference = elapsed(lambda: any(p.search(text) for p in secret_scan._UPLOAD_SHAPES))
    actual = elapsed(lambda: secret_scan._leaks("notes.txt", text.encode(), PLATFORM))
    assert actual < reference * 0.65, (actual, reference)
