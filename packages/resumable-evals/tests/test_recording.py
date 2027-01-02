import os

from resumable_evals.recording import Recording


def test_append_and_reload(tmp_path):
    """Appended events read back in order after reopening."""
    p = tmp_path / "ep.jsonl"
    r = Recording(p)
    r.append(0, "model", {"m": "hi"}, {"text": "call ls"})
    r.append(0, "tool", {"tool": "ls"}, "a.txt")
    again = Recording(p)
    assert [e.kind for e in again.events] == ["model", "tool"]
    assert again.last_step == 0


def test_torn_final_line_is_dropped(tmp_path):
    """A torn final line from a crash is dropped on load."""
    p = tmp_path / "ep.jsonl"
    r = Recording(p)
    r.append(0, "tool", {"tool": "ls"}, "a.txt")
    with p.open("ab") as f:
        f.write(b'{"seq":1,"step":1,"kind":"to')
    assert len(Recording(p).events) == 1


def test_append_after_torn_line_stays_readable(tmp_path):
    """Appending after a torn line leaves the file readable."""
    p = tmp_path / "ep.jsonl"
    Recording(p).append(0, "tool", {"tool": "ls"}, "a.txt")
    with p.open("ab") as f:
        f.write(b'{"seq":1,"step":1,"kind":"to')
    resumed = Recording(p)
    resumed.append(1, "tool", {"tool": "cat"}, "hello")
    again = Recording(p)
    assert [e.request["tool"] for e in again.events] == ["ls", "cat"]
    assert [e.seq for e in again.events] == [0, 1]


def test_a_new_recordings_directory_entries_are_fsynced(tmp_path, monkeypatch):
    """The first append fsyncs every directory it created entries in; later ones
    fsync only the file."""
    synced = []
    real = os.fsync
    monkeypatch.setattr(
        os, "fsync", lambda fd: (synced.append(os.fstat(fd).st_ino), real(fd))
    )
    rec = Recording(tmp_path / "ep" / "model.jsonl")
    rec.append(0, "model", {"q": 1}, {"a": 1})
    dirs = {(tmp_path / "ep").stat().st_ino, tmp_path.stat().st_ino}
    assert dirs <= set(synced)
    synced.clear()
    rec.append(1, "model", {"q": 2}, {"a": 2})
    assert synced == [rec.path.stat().st_ino]
