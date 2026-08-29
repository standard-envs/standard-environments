from pathlib import PurePosixPath

import pytest
from pydantic import ValidationError

from ge_core.dataset_pipeline import (
    DatasetPipelineDefinition,
    DatasetSource,
    SourceIdentity,
    conversion_identity,
)


def test_conversion_identity_binds_every_conversion_input() -> None:
    source = SourceIdentity(kind="git_commit", value="a" * 40)

    identity = conversion_identity(
        source=source,
        adapter_name="deliverable-rubric",
        adapter_version="plugin@" + "b" * 40,
        mapping_digest="sha256:" + "c" * 64,
        task_identity="aa-briefcase/lite:w1-t1",
        destination_identity="aa-briefcase/lite:1",
    )

    assert identity == (
        "sha256:b26f251f3204e5d67a62963425df920ccb55b3c57ec0741f2516b7f207146e0a"
    )


def test_conversion_identity_changes_when_mapping_changes() -> None:
    common = {
        "source": SourceIdentity(kind="git_commit", value="a" * 40),
        "adapter_name": "deliverable-rubric",
        "adapter_version": "plugin@" + "b" * 40,
        "task_identity": "aa-briefcase/lite:w1-t1",
        "destination_identity": "aa-briefcase/lite:1",
    }

    first = conversion_identity(mapping_digest="sha256:" + "c" * 64, **common)
    second = conversion_identity(mapping_digest="sha256:" + "d" * 64, **common)

    assert first != second


@pytest.mark.parametrize(
    "field,value",
    [
        ("dataset_root", "/mnt/HDD14TB/datasets/harbor-datasets/aa-briefcase-lite"),
        ("tasks_path", "../outside/tasks"),
        ("manifest_path", "aa-briefcase-lite/tasks/../../secret"),
        ("tasks_path", "another-dataset/tasks"),
        ("manifest_path", "aa-briefcase-lite/tasks/other.toml"),
    ],
)
def test_dataset_source_refuses_host_or_escaping_paths(field: str, value: str) -> None:
    values = {
        "source_id": "ArtificialAnalysis/AA-Briefcase-Lite",
        "source_revision": "a" * 40,
        "dataset_root": PurePosixPath("aa-briefcase-lite"),
        "tasks_path": PurePosixPath("aa-briefcase-lite/tasks"),
        "manifest_path": PurePosixPath("aa-briefcase-lite/tasks/dataset.toml"),
    }
    values[field] = PurePosixPath(value)

    with pytest.raises(ValidationError):
        DatasetSource(**values)


def test_pipeline_identity_includes_manifest_path_not_only_physical_root() -> None:
    base = {
        "catalog_dataset_id": "enterpriseops/enterpriseops",
        "dataset_root": PurePosixPath("enterpriseops"),
        "tasks_path": PurePosixPath("enterpriseops/tasks"),
        "manifest_path": PurePosixPath("enterpriseops/tasks/dataset.toml"),
        "task_index_path": PurePosixPath("enterpriseops/task-index.json"),
        "source_id": "ServiceNow/BrowserGym",
        "source_revision": "a" * 40,
        "family": "compose-gym",
        "readiness": "blocked",
        "task_count": 649,
        "adapter_name": "compose-gym",
        "adapter_version": "plugin@" + "b" * 40,
        "mapping_digest": "sha256:" + "c" * 64,
    }
    default = DatasetPipelineDefinition(**base)
    plus_five = DatasetPipelineDefinition(
        **{
            **base,
            "catalog_dataset_id": "enterpriseops/enterpriseops-plus_5",
            "tasks_path": PurePosixPath("enterpriseops/tasks-plus_5_tools"),
            "manifest_path": PurePosixPath(
                "enterpriseops/tasks-plus_5_tools/dataset.toml"
            ),
            "task_index_path": PurePosixPath(
                "enterpriseops/task-index-plus_5_tools.json"
            ),
            "task_count": 637,
        }
    )

    assert default.logical_key == (
        "enterpriseops/enterpriseops",
        "enterpriseops/tasks/dataset.toml",
    )
    assert plus_five.logical_key == (
        "enterpriseops/enterpriseops-plus_5",
        "enterpriseops/tasks-plus_5_tools/dataset.toml",
    )
    assert default.logical_key != plus_five.logical_key


def _pipeline_definition_values() -> dict[str, object]:
    return {
        "catalog_dataset_id": "enterpriseops/enterpriseops",
        "dataset_root": PurePosixPath("enterpriseops"),
        "tasks_path": PurePosixPath("enterpriseops/tasks"),
        "manifest_path": PurePosixPath("enterpriseops/tasks/dataset.toml"),
        "task_index_path": PurePosixPath("enterpriseops/indexes/tasks.json"),
        "source_id": "ServiceNow/BrowserGym",
        "source_revision": "a" * 40,
        "family": "compose-gym",
        "readiness": "runnable",
        "task_count": 649,
        "adapter_name": "catalog-adoption",
        "adapter_version": "1",
        "mapping_digest": "sha256:" + "b" * 64,
    }


def test_pipeline_definition_keeps_explicit_task_index_identity() -> None:
    definition = DatasetPipelineDefinition(**_pipeline_definition_values())

    assert definition.task_index_path == PurePosixPath(
        "enterpriseops/indexes/tasks.json"
    )


@pytest.mark.parametrize(
    "task_index_path",
    [
        PurePosixPath("outside/task-index.json"),
        PurePosixPath("enterpriseops/../task-index.json"),
        PurePosixPath("/mnt/datasets/task-index.json"),
    ],
)
def test_pipeline_definition_confines_task_index_below_dataset_root(
    task_index_path: PurePosixPath,
) -> None:
    values = _pipeline_definition_values()
    values["task_index_path"] = task_index_path

    with pytest.raises(ValidationError):
        DatasetPipelineDefinition(**values)


def test_pipeline_definition_keeps_schema_1_0_admission_identity_nullable() -> None:
    definition = DatasetPipelineDefinition(**_pipeline_definition_values())

    assert definition.admission_path is None
    assert definition.admission_digest is None
    assert definition.admission_decision is None


def test_pipeline_definition_accepts_a_pinned_admission_identity() -> None:
    definition = DatasetPipelineDefinition(
        **_pipeline_definition_values(),
        admission_path=PurePosixPath("enterpriseops/admission.json"),
        admission_digest="sha256:" + "c" * 64,
        admission_decision="pass",
    )

    assert definition.admission_path == PurePosixPath("enterpriseops/admission.json")
    assert definition.admission_digest == "sha256:" + "c" * 64
    assert definition.admission_decision == "pass"


def test_pipeline_definition_accepts_reference_pending_root_validation() -> None:
    definition = DatasetPipelineDefinition(
        **_pipeline_definition_values(),
        admission_path=PurePosixPath("enterpriseops/admission.json"),
        admission_digest="sha256:" + "c" * 64,
    )

    assert definition.admission_path == PurePosixPath("enterpriseops/admission.json")
    assert definition.admission_digest == "sha256:" + "c" * 64
    assert definition.admission_decision is None


@pytest.mark.parametrize(
    "present_fields",
    [
        ("admission_path",),
        ("admission_digest",),
        ("admission_decision",),
        ("admission_path", "admission_decision"),
        ("admission_digest", "admission_decision"),
    ],
)
def test_pipeline_definition_rejects_partial_admission_identity(
    present_fields: tuple[str, ...],
) -> None:
    admission = {
        "admission_path": PurePosixPath("enterpriseops/admission.json"),
        "admission_digest": "sha256:" + "c" * 64,
        "admission_decision": "pass",
    }
    values = _pipeline_definition_values()
    values.update({field: admission[field] for field in present_fields})

    with pytest.raises(ValidationError, match="all be present or all be absent"):
        DatasetPipelineDefinition(**values)


@pytest.mark.parametrize(
    "field,value",
    [
        ("admission_path", PurePosixPath("/mnt/datasets/admission.json")),
        ("admission_path", PurePosixPath("C:/Users/dave/admission.json")),
        ("admission_path", PurePosixPath(r"C:\Users\dave\admission.json")),
        ("admission_path", PurePosixPath(r"enterpriseops\admission.json")),
        ("admission_path", PurePosixPath("enterpriseops/../admission.json")),
        ("admission_digest", "sha256:" + "C" * 64),
        ("admission_digest", "c" * 64),
        ("admission_decision", "pending"),
    ],
)
def test_pipeline_definition_rejects_invalid_admission_identity(
    field: str, value: object
) -> None:
    values = _pipeline_definition_values()
    values.update(
        {
            "admission_path": PurePosixPath("enterpriseops/admission.json"),
            "admission_digest": "sha256:" + "c" * 64,
            "admission_decision": "pass",
        }
    )
    values[field] = value

    with pytest.raises(ValidationError):
        DatasetPipelineDefinition(**values)
