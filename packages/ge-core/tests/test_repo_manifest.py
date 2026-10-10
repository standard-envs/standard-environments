"""`ge.toml` v1 (stage 1 of repo sources): what a connected repository declares."""

import pytest

from ge_core.repo_manifest import ManifestInvalid, parse_manifest

VALID = b"""
schema = 1

[generate]
command = ["python", "scripts/build_tasks.py"]
output = "build/tasks"

[pipeline]
digest_command = ["python", "scripts/pipeline_digest.py"]

[[images]]
name = "review"
dockerfile = "docker/review.Dockerfile"

[[arms]]
name = "plain"

[[arms]]
name = "vector"
weight = "heavy"

[later]
unknown = "ignored"
"""


def test_a_v1_manifest_reads_with_defaults_and_ignores_unknown_keys() -> None:
    """Unknown keys are ignored so a newer manifest still reads here."""
    manifest = parse_manifest(VALID)

    assert manifest.generate.command == ["python", "scripts/build_tasks.py"]
    assert manifest.images[0].context == "."
    assert [(arm.name, arm.weight) for arm in manifest.arms] == [
        ("plain", "light"),
        ("vector", "heavy"),
    ]


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"schema = [", "not TOML"),
        (b"schema = 2\n", "schema"),
        (
            VALID.replace(b'output = "build/tasks"', b'output = "../escape"'),
            "generate.output",
        ),
        (
            VALID.replace(b'output = "build/tasks"', b'output = "a..b"'),
            "generate.output",
        ),
        (
            VALID.replace(b'output = "build/tasks"', b'output = "a\\u0000b"'),
            "generate.output",
        ),
        (
            VALID.replace(b'"docker/review.Dockerfile"', b'"/etc/x"'),
            "images.0.dockerfile",
        ),
        (VALID.replace(b'weight = "heavy"', b'weight = "huge"'), "arms.1.weight"),
        (b"schema = 1\n", "generate"),
        (VALID + b'\n[gate]\nevidence = "task.toml"\n', "gate.evidence"),
        (VALID + b'\n[gate]\nevidence = "instruction.md"\n', "gate.evidence"),
        (b"#" * (64 * 1024 + 1), "over 65536 bytes"),
    ],
)
def test_an_invalid_manifest_says_what_is_wrong(raw: bytes, reason: str) -> None:
    """The settings page shows this reason beside the repository."""
    with pytest.raises(ManifestInvalid, match=reason):
        parse_manifest(raw)
