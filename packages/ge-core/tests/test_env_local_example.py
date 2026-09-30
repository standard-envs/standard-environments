""".env.local.example: both local modes load as Settings and pass the D6 guard."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ge_core.config import Settings

EXAMPLE = Path(__file__).resolve().parents[3] / ".env.local.example"
# What an operator fills in for the blanks and <placeholders>.
FILLED = {
    "GE_API_DATABASE_URL": "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_dev_djb",
    "GE_SECRETS__KMS_KEY": (
        "projects/p/locations/us-east1/keyRings/ge-dev/cryptoKeys/ge-dev-vault"
    ),
    "GE_API_CLOUD_SQL_INSTANCE": "general-envs-poc-20260824:us-east1:ge-dev-pg",
    "GE_API_CLOUD_SQL_IMPERSONATE": (
        "ge-dev-runtime@general-envs-poc-20260824.iam.gserviceaccount.com"
    ),
    "GE_SECRETS__VAULT_BUCKET": "p-vault",
    "GE_STORAGE__BUCKET": "general-envs-poc-20260824-cas",
    "GE_STORAGE__PROJECT": "general-envs-poc-20260824",
    "GE_STORAGE__SIGNING_SERVICE_ACCOUNT": (
        "ge-poc-storage@general-envs-poc-20260824.iam.gserviceaccount.com"
    ),
    # The disabled export scripts/aws_batch_estate.py saves before an estate is planned.
    "GE_AWSBATCH": (
        '{"account_id": "123456789012", "home_region": "us-east-1", '
        '"enabled": false, "profile": "ge-awsbatch-worker", "regions": []}'
    ),
    "GE_API_IMAGE_BUILD_HOST": "beast",
    "GE_API_DATASET_CATALOG_ROOT": "/home/dave/general-environments-datasets",
}


def _block(mode: str) -> dict[str, str]:
    text = EXAMPLE.read_text().split("# --- ")
    block = next(part for part in text if part.startswith(mode))
    values: dict[str, str] = {}
    for line in block.splitlines()[1:]:
        line = line.removeprefix("# ").split("#", 1)[0].strip()
        if not line.startswith("GE_") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = FILLED.get(key, value.replace("<user>", "djb")) or FILLED[key]
    return values


@pytest.mark.parametrize("mode", ["Shared mode", "Isolated mode"])
def test_each_local_mode_loads_and_uses_the_local_temporal(
    mode: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)  # no stray .env, and no ambient GE_* settings
    for name in [name for name in os.environ if name.startswith("GE_")]:
        monkeypatch.delenv(name)
    for key, value in _block(mode).items():
        monkeypatch.setenv(key, value)

    settings = Settings(data_dir=tmp_path)

    assert settings.is_local_environment
    assert settings.temporal.endpoint == "localhost:7233"
    assert settings.temporal.tls_cert_file is None
