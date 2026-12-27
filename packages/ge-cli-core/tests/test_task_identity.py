"""Preserve the spelling and peer values of a qualified TOML declaration."""

import pytest

from ge_cli_core.harbor.task_identity import qualified_upload_toml


@pytest.mark.parametrize(
    ("source", "qualified"),
    [
        (
            b'task = {extra = "demo", name = "demo"}',
            b'task = {extra = "demo", name = "owner/demo"}',
        ),
        (
            b'"task".name  = "d\\u0065mo" # escaped',
            b'"task".name  = "owner/d\\u0065mo" # escaped',
        ),
        (
            b'[task]\r\nname = """\r\ndemo"""\r\n',
            b'[task]\r\nname = """\r\nowner/demo"""\r\n',
        ),
        (
            b'[metadata]\nx = nan\n[task]\nname = "demo"\n',
            b'[metadata]\nx = nan\n[task]\nname = "owner/demo"\n',
        ),
    ],
)
def test_qualify_changes_only_the_literal_value(
    source: bytes, qualified: bytes
) -> None:
    """Check inline, escaped, multiline and unrelated NaN values byte for byte."""
    assert qualified_upload_toml(source, "owner") == qualified
