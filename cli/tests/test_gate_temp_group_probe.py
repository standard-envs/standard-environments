"""Cheap dead-group probes retain conservative process cleanup."""

from unittest.mock import Mock

import pytest

from scripts import gate_temp


def test_absent_process_group_needs_no_process_table_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent group cannot hold a gate's temporary files open."""
    killpg = Mock(side_effect=ProcessLookupError)
    members = Mock(side_effect=AssertionError("unexpected process table scan"))
    monkeypatch.setattr(gate_temp.os, "killpg", killpg)
    monkeypatch.setattr(gate_temp, "_group_members", members)

    assert gate_temp.group_alive(42) is False
    killpg.assert_called_once_with(42, 0)
    members.assert_not_called()


@pytest.mark.parametrize("probe_error", [None, PermissionError, InterruptedError])
def test_existing_or_unreadable_group_still_checks_its_live_members(
    monkeypatch: pytest.MonkeyPatch, probe_error: type[OSError] | None
) -> None:
    """A possible group can contain live descendants or only zombies."""
    killpg = Mock(side_effect=probe_error)
    members = Mock(side_effect=[{43}, set()])
    monkeypatch.setattr(gate_temp.os, "killpg", killpg)
    monkeypatch.setattr(gate_temp, "_group_members", members)

    assert gate_temp.group_alive(42) is True
    assert gate_temp.group_alive(42) is False
    assert members.call_count == 2


def test_a_reused_live_leader_still_needs_its_recorded_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later group cannot keep another gate's directory alive."""
    monkeypatch.setattr(gate_temp.os, "killpg", Mock())
    monkeypatch.setattr(gate_temp, "_group_members", Mock(return_value={42}))
    monkeypatch.setattr(gate_temp, "_identity", Mock(return_value="new-owner"))

    assert gate_temp._group_alive("42", "old-owner") is False
    assert gate_temp._group_alive("42", "new-owner") is True


def test_a_group_with_an_exited_leader_and_live_child_stays_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reparented child keeps its departed leader's group alive."""
    leader = Mock(side_effect=ProcessLookupError)
    group = Mock()
    monkeypatch.setattr(gate_temp.os, "kill", leader)
    monkeypatch.setattr(gate_temp.os, "killpg", group)
    monkeypatch.setattr(gate_temp, "_group_members", Mock(return_value={43}))

    assert gate_temp._group_alive("42", "original-leader") is True
    group.assert_called_once_with(42, 0)
    leader.assert_not_called()


def test_a_group_id_outside_pid_range_is_dead(monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed marker cannot crash the gate's cleanup pass."""
    killpg = Mock(side_effect=OverflowError)
    members = Mock(side_effect=AssertionError("unexpected process table scan"))
    monkeypatch.setattr(gate_temp.os, "killpg", killpg)
    monkeypatch.setattr(gate_temp, "_group_members", members)

    assert gate_temp.group_alive(2**80) is False
    members.assert_not_called()
