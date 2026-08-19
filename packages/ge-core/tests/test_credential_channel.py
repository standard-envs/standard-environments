from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_core.credential_channel import read_role_credential_channel


def _channel(path: Path, payload: object, *, mode: int = 0o600) -> Path:
    path.write_text(json.dumps(payload))
    path.chmod(mode)
    return path


def test_reads_exact_owner_private_role_channel(tmp_path: Path) -> None:
    secret = "line one\nline two = exact"
    path = _channel(
        tmp_path / "judge.json",
        {"env": {"OPENAI_API_KEY": secret}, "unset": ["CODEX_HOME"]},
    )

    channel = read_role_credential_channel(path)

    assert channel.env == {"OPENAI_API_KEY": secret}
    assert channel.unset == frozenset({"CODEX_HOME"})


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o666])
def test_rejects_channel_readable_by_other_users(tmp_path: Path, mode: int) -> None:
    path = _channel(tmp_path / "judge.json", {"env": {}, "unset": []}, mode=mode)

    with pytest.raises(ValueError, match="mode 0600"):
        read_role_credential_channel(path)


def test_rejects_symlinked_channel(tmp_path: Path) -> None:
    target = _channel(tmp_path / "target.json", {"env": {}, "unset": []})
    path = tmp_path / "judge.json"
    path.symlink_to(target)

    with pytest.raises(ValueError, match="regular file"):
        read_role_credential_channel(path)


def test_consumes_channel_after_read(tmp_path: Path) -> None:
    path = _channel(tmp_path / "judge.json", {"env": {}, "unset": []})

    read_role_credential_channel(path, consume=True)

    assert not path.exists()
