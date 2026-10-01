"""The documented local modes load as Settings and use loopback Temporal."""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

from ge_core.config import IdentityBackend, Settings

EXAMPLE = Path(__file__).resolve().parents[3] / ".env.local.example"
# What an operator fills in for the blanks and <placeholders>.
FILLED = {
    "GE_API_DATABASE_URL": "postgresql+asyncpg://developer%40p.iam@/ge",
    "GE_IDENTITY__WORKOS_CLIENT_ID": "client_localtest",
    "GE_IDENTITY__OIDC_ISSUER": "https://api.workos.com/user_management/client_localtest",
    "GE_SECRETS__KMS_KEY": (
        "projects/p/locations/us-east1/keyRings/ge-dev/cryptoKeys/ge-dev-vault"
    ),
    "GE_API_CLOUD_SQL_INSTANCE": "general-envs-poc-20260824:us-east1:ge-dev-pg",
    "GE_API_CLOUD_SQL_IMPERSONATE": (
        "ge-developer-test@general-envs-poc-20260824.iam.gserviceaccount.com"
    ),
    "GE_SECRETS__VAULT_BUCKET": "p-vault",
    "GE_STORAGE__BUCKET": "general-envs-poc-20260824-cas",
    "GE_STORAGE__PROJECT": "general-envs-poc-20260824",
    "GE_STORAGE__SIGNING_SERVICE_ACCOUNT": (
        "ge-developer-test@general-envs-poc-20260824.iam.gserviceaccount.com"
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
    """Fill one documented mode with representative configuration values."""
    text = EXAMPLE.read_text().split("# --- ")
    block = next(part for part in text if part.startswith(mode))
    values: dict[str, str] = {}
    for line in block.splitlines()[1:]:
        line = line.removeprefix("# ").split("#", 1)[0].strip()
        if not line.startswith("GE_") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.replace("<user>", "djb").replace("<checkout>", "onboarding")
        values[key] = (
            FILLED.get(key, value)
            if not value or re.search(r"<[^>]+>", value)
            else value
        )
    return values


@pytest.mark.parametrize("mode", ["Developer mode", "Shared mode", "Isolated mode"])
def test_each_local_mode_loads_and_uses_the_local_temporal(
    mode: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each documented mode keeps workflows on local loopback Temporal."""
    monkeypatch.chdir(tmp_path)  # no stray .env, and no ambient GE_* settings
    for name in [name for name in os.environ if name.startswith("GE_")]:
        monkeypatch.delenv(name)
    for key, value in _block(mode).items():
        monkeypatch.setenv(key, value)

    settings = Settings(data_dir=tmp_path)

    assert settings.is_local_environment
    assert settings.temporal.endpoint == "localhost:7233"
    assert settings.temporal.tls_cert_file is None
    if mode == "Isolated mode":
        values = _block(mode)
        assert values["GE_API_DATABASE_URL"] == (
            "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_dev_djb"
        )
        assert "GE_API_CLOUD_SQL_INSTANCE" not in values
        assert settings.storage.backend.value == "local"
        assert settings.secrets.backend.value == "file"


def test_copying_the_example_defaults_to_personal_workos_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Copying the template cannot silently select the owner's shared dev user."""
    monkeypatch.chdir(tmp_path)
    for name in [name for name in os.environ if name.startswith("GE_")]:
        monkeypatch.delenv(name)
    values = dotenv_values(EXAMPLE)
    for key, value in values.items():
        monkeypatch.setenv(key, FILLED.get(key, value or ""))
    settings = Settings(data_dir=tmp_path)
    assert settings.identity.backend is IdentityBackend.OIDC
    assert settings.identity.workos_client_id == "client_localtest"
    assert settings.secrets.backend.value == "kms"
    assert settings.storage.backend.value == "gcs"
    assert settings.temporal.endpoint == "localhost:7233"


def test_documented_web_configuration_matches_setup_output(tmp_path: Path) -> None:
    """The helper produces every key shown as its resulting web configuration."""
    guide = (EXAMPLE.parent / "CONTRIBUTING.md").read_text()
    block = guide.split("The resulting `web/.env.local` settings are:", 1)[1]
    documented = dotenv_values(
        stream=io.StringIO(block.split("```dotenv\n", 1)[1].split("```", 1)[0])
    )
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    helper = scripts / "setup_local_workos.py"
    helper.write_bytes((EXAMPLE.parent / "scripts/setup_local_workos.py").read_bytes())
    (tmp_path / "web").mkdir()
    (tmp_path / ".env").write_text(
        "GE_ENVIRONMENT_NAME=local\nGE_API_DATABASE_URL=postgresql+asyncpg://iam%40p.iam@/ge\n"
    )
    result = subprocess.run(
        [sys.executable, str(helper), "--client-id", "client_synthetic123"],
        env={},
        capture_output=True,
        text=True,
        check=True,
    )
    generated = dotenv_values(tmp_path / "web/.env.local")
    assert generated["WORKOS_API_KEY"] == ""
    password = generated["WORKOS_COOKIE_PASSWORD"]
    assert password and password not in result.stdout + result.stderr
    assert documented.keys() <= generated.keys()
    for key, value in documented.items():
        if value and not re.search(r"<[^>]+>", value):
            assert generated[key] == value


def test_contributor_setup_requests_a_distinct_developer_identity() -> None:
    """The copyable setup cannot request the hosted account's impersonation token."""
    guide = (EXAMPLE.parent / "CONTRIBUTING.md").read_text()
    commands = re.findall(r"```bash\n(.*?)```", guide, re.DOTALL)
    targets = re.findall(
        r"--impersonate-service-account=['\"]([^'\"]+)", "\n".join(commands)
    )
    assert targets == ["<developer-service-account-email>"]
    values = dotenv_values(EXAMPLE)
    assert values["GE_API_DATABASE_URL"] == (
        "postgresql+asyncpg://<percent-encoded-developer-iam-user>@/ge"
    )
