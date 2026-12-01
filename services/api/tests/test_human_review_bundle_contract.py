"""A single native task bundle preserves both additive parse contracts."""

import json
from pathlib import Path

from human_reviews_support import DESCRIPTOR

from ge_api.services.bundles import parse_bundle
from ge_api.testing import write_bundle


def test_bundle_preserves_review_metadata_and_declared_limits(tmp_path: Path) -> None:
    """The same parsed bundle keeps its review role, descriptor and resource facts."""
    root = write_bundle(tmp_path / "combined")
    with (root / "task.toml").open("a") as stream:
        stream.write("\n[agent]\ntimeout_sec = 11700\n")
        stream.write('[metadata.ge]\nmachine_result_role = "execution_integrity"\n')
        stream.write("[metadata.human_review]\n")
        stream.write(
            "\n".join(
                f"{key} = {json.dumps(value)}" for key, value in DESCRIPTOR.items()
            )
            + "\n"
        )
    metadata = parse_bundle(root)
    assert metadata.review_metadata == {
        "metadata": {
            "ge": {"machine_result_role": "execution_integrity"},
            "human_review": DESCRIPTOR,
        }
    }
    assert metadata.declared_limits.declared_agent_timeout_sec == 11700
    assert metadata.declared_limits.declared_cpus == 1
    assert metadata.declared_limits.declared_mcp_servers == 1
    assert metadata.declared_limits.declared_instruction_bytes == len(
        (root / "instruction.md").read_bytes()
    )
