from __future__ import annotations

import importlib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ge_api import cli
from ge_core.adapters.dev_identity import DevHeaderIdentity
from ge_core.ports.identity import Role

MODULE_NAME = "ge_api.services.harbor_dataset_import"
DATASET_ROOT = Path(__file__).parent / "data/harbor-dataset-v1"
MANIFEST_DIGEST = (
    "sha256:5cd193eafbf36d23af685f5730e05860a2bca27ea1bb23e094ad3569d2a2bc4c"
)


def harbor_dataset_module() -> ModuleType:
    try:
        return importlib.import_module(MODULE_NAME)
    except ModuleNotFoundError as exc:
        if exc.name == MODULE_NAME:
            pytest.fail(
                "ticket 116 M1 is missing ge_api.services.harbor_dataset_import",
                pytrace=False,
            )
        raise


async def test_canonical_dry_run_cli_delegates_without_legacy_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = harbor_dataset_module()
    reached: dict[str, Any] = {}

    class ImporterReached(RuntimeError):
        pass

    class ImporterSpy:
        def __init__(self, *args: object, **kwargs: object) -> None:
            reached["constructor_args"] = args
            reached["constructor_kwargs"] = kwargs
            self.publisher = kwargs["publisher"]

        async def import_harbor_dataset(
            self,
            manifest_location: object,
            expected_digest: str,
            *,
            dry_run: bool = False,
        ) -> object:
            reached["manifest_location"] = manifest_location
            reached["expected_digest"] = expected_digest
            reached["dry_run"] = dry_run
            reached["publisher"] = self.publisher
            raise ImporterReached

    def forbidden_legacy_dependency(*args: object, **kwargs: object) -> Any:
        raise AssertionError(
            "canonical dry run constructed a legacy platform dependency"
        )

    monkeypatch.setattr(cli, "HarborDatasetImporter", ImporterSpy, raising=False)
    monkeypatch.setattr(cli, "ManifestLocation", module.ManifestLocation, raising=False)
    monkeypatch.setattr(
        cli, "LocalManifestReader", module.LocalManifestReader, raising=False
    )
    monkeypatch.setattr(
        cli,
        "RejectingDatasetPublisher",
        module.RejectingDatasetPublisher,
        raising=False,
    )
    for attribute in (
        "build_object_storage",
        "get_settings",
        "session_scope",
        "_ensure_user",
        "ingest_dataset",
    ):
        monkeypatch.setattr(cli, attribute, forbidden_legacy_dependency)

    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(DATASET_ROOT),
            "--expected-digest",
            MANIFEST_DIGEST,
            "--dry-run",
            "--as-user",
            "dev-admin",
        ]
    )

    with pytest.raises(ImporterReached):
        await cli._run_dataset(args)

    constructor = reached["constructor_kwargs"]
    assert reached["constructor_args"] == ()
    assert constructor["principal"] == await DevHeaderIdentity().principal_for(
        "dev-admin"
    )
    assert constructor["principal"].role is Role.ADMIN
    assert type(constructor["reader"]).__name__ == "LocalManifestReader"
    assert type(constructor["publisher"]).__name__ == "RejectingDatasetPublisher"
    assert reached["manifest_location"] == module.ManifestLocation(root=DATASET_ROOT)
    assert reached["expected_digest"] == MANIFEST_DIGEST
    assert reached["dry_run"] is True


@pytest.mark.parametrize(
    "user_id",
    [
        "dev-contributor",
        "dev-reviewer",
        "dev-lab",
        "unknown-user",
        "admin",
    ],
)
async def test_canonical_dry_run_refuses_non_admin_identity_before_importer_or_io(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    user_id: str,
) -> None:
    module = harbor_dataset_module()

    class ImporterMustNotConstruct:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pytest.fail("unauthorized canonical CLI constructed HarborDatasetImporter")

    def root_must_not_open(*args: object, **kwargs: object) -> int:
        pytest.fail("unauthorized canonical CLI opened the dataset root")

    def legacy_must_not_construct(*args: object, **kwargs: object) -> object:
        pytest.fail("canonical authorization constructed a legacy dependency")

    monkeypatch.setattr(cli, "HarborDatasetImporter", ImporterMustNotConstruct)
    monkeypatch.setattr(module.LocalManifestReader, "open_root", root_must_not_open)
    for attribute in (
        "build_object_storage",
        "get_settings",
        "session_scope",
        "_ensure_user",
        "ingest_dataset",
    ):
        monkeypatch.setattr(cli, attribute, legacy_must_not_construct)
    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(DATASET_ROOT),
            "--expected-digest",
            MANIFEST_DIGEST,
            "--dry-run",
            "--as-user",
            user_id,
        ]
    )

    result = await cli._run_dataset(args)

    assert result == 2
    assert "admin" in capsys.readouterr().err.lower()
