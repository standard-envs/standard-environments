"""The committed gateway-smoke ledger is found from the checkout, not the cwd."""

from __future__ import annotations

import os
from pathlib import Path

from ge_core.config import RegistrySettings, _default_smoke_proof_seed


def test_seed_ledger_is_found_from_outside_the_checkout(monkeypatch, tmp_path: Path):
    checkout = Path(__file__).resolve().parents[3]
    expected = checkout / "okf" / "research" / "gateway-smokes.json"
    assert expected.is_file()
    monkeypatch.chdir(tmp_path)

    assert _default_smoke_proof_seed() == expected
    assert RegistrySettings().smoke_proof_seed == expected


def test_seed_ledger_setting_can_be_overridden(monkeypatch, tmp_path: Path):
    override = tmp_path / "ledger.json"
    settings = RegistrySettings(smoke_proof_seed=override)
    assert settings.smoke_proof_seed == override
    assert os.environ.get("GE_REGISTRY__SMOKE_PROOF_SEED") is None
