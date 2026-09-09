import hashlib
import os

import pytest

from ge_core.benchmark_agents.archipelago_delivery import deliver_answer


@pytest.mark.parametrize("existing", [None, b"", "Different answer: £7".encode()])
def test_delivery_retains_exact_bytes_and_reports_their_origin(tmp_path, existing):
    path = tmp_path / "answer.md"
    if existing is not None:
        path.write_bytes(existing)
    receipt = deliver_answer(str(path), "Native answer: £9\n")
    expected = existing or "Native answer: £9\n".encode()
    assert path.read_bytes() == expected
    assert receipt["source"] == ("existing_file" if existing else "native_final_answer")
    assert receipt["bytes"] == len(expected)
    assert receipt["sha256"] == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("answer", [None, "", "  \n"])
def test_empty_native_answer_cannot_deliver_prose(tmp_path, answer):
    path = tmp_path / "answer.md"
    with pytest.raises(ValueError, match="empty"):
        deliver_answer(str(path), answer)
    assert not path.read_bytes()


@pytest.mark.parametrize("existing", [b" \n", b"\xff", b"x" * (8 * 1024 * 1024 + 1)])
def test_unusable_existing_file_is_not_replaced(tmp_path, existing):
    path = tmp_path / "answer.md"
    path.write_bytes(existing)
    with pytest.raises(ValueError):
        deliver_answer(str(path), "replacement")
    assert path.read_bytes() == existing


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory"])
def test_delivery_refuses_special_or_shared_files(tmp_path, kind):
    path = tmp_path / "answer.md"
    protected = tmp_path / "protected"
    protected.write_bytes(b"")
    if kind == "symlink":
        path.symlink_to(protected)
    elif kind == "hardlink":
        path.hardlink_to(protected)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    with pytest.raises((OSError, ValueError)):
        deliver_answer(str(path), "must not write")
    assert protected.read_bytes() == b""


def test_delivery_does_not_create_missing_parent_directories(tmp_path):
    with pytest.raises(FileNotFoundError):
        deliver_answer(str(tmp_path / "missing" / "answer.md"), "answer")
    assert not (tmp_path / "missing").exists()
