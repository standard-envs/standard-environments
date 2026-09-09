import pytest

from ge_core.harbor.native_launch import (
    NativeLaunchRefused,
    load_native_launch_registry,
)
from ge_core.harbor.native_task import native_task_images, native_task_images_from_files

MAIN = "sha256:" + "a" * 64
JUDGE = "sha256:" + "b" * 64
SERVICE = "registry.example/service@sha256:" + "c" * 64


def test_stored_control_files_use_the_same_image_contract_without_materializing():
    files = {
        "task.toml": f'[environment]\ndocker_image = "{MAIN}"\n'.encode(),
        "environment/docker-compose.yaml": (
            f'services:\n  main:\n    image: "{SERVICE}"\n'
        ).encode(),
    }
    assert native_task_images_from_files(files) == (("main", SERVICE),)


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"task.toml": b"\xff"},
        {"task.toml": b"x" * (1024 * 1024 + 1)},
        {"task.toml": b'[environment]\ndocker_image = "mutable:latest"\n'},
    ],
)
def test_stored_control_files_cannot_bypass_missing_invalid_or_bounded_input(files):
    with pytest.raises(NativeLaunchRefused):
        native_task_images_from_files(files)


def task(tmp_path, *, separate=False):
    (tmp_path / "environment").mkdir()
    (tmp_path / "tests").mkdir()
    source = f'[environment]\ndocker_image = "{MAIN}"\n'
    if separate:
        source += (
            '[verifier]\nenvironment_mode = "separate"\n'
            f'[verifier.environment]\ndocker_image = "{JUDGE}"\n'
        )
    (tmp_path / "task.toml").write_text(source)
    return tmp_path


def test_plain_prebuilt_task_and_separate_verifier_have_named_identities(tmp_path):
    root = task(tmp_path, separate=True)
    assert native_task_images(root) == (("main", MAIN), ("verifier", JUDGE))


def test_unused_dockerfile_does_not_replace_explicit_prebuilt_image(tmp_path):
    root = task(tmp_path)
    (root / "environment/Dockerfile").write_text("FROM mutable:latest\n")
    assert native_task_images(root) == (("main", MAIN),)


def test_compose_main_override_and_sidecar_are_effective_images(tmp_path):
    root = task(tmp_path, separate=True)
    (root / "environment/docker-compose.yaml").write_text(
        f'services:\n  main:\n    image: "{SERVICE}"\n  gym:\n    image: "{JUDGE}"\n'
    )
    (root / "tests/docker-compose.yaml").write_text(
        'services:\n  main:\n    image: "${PREBUILT_IMAGE_NAME}"\n'
        f'  grader-helper:\n    image: "{SERVICE}"\n'
    )
    assert native_task_images(root) == (
        ("environment/gym", JUDGE),
        ("main", SERVICE),
        ("verifier", JUDGE),
        ("verifier/grader-helper", SERVICE),
    )


def test_compose_can_supply_prebuilt_main_without_toml_image(tmp_path):
    root = task(tmp_path)
    (root / "task.toml").write_text("[environment]\n")
    (root / "environment/docker-compose.yaml").write_text(
        f'services:\n  main:\n    image: "{MAIN}"\n'
    )
    assert native_task_images(root) == (("main", MAIN),)


@pytest.mark.parametrize(
    "compose",
    [
        "services:\n  main:\n    image: mutable:latest\n",
        "services:\n  main:\n    image: ${HOST_IMAGE}\n",
        "services:\n  main:\n    build: .\n",
        "services:\n  sidecar:\n    command: echo unknown image\n",
        "include: other.yaml\nservices: {}\n",
        "services:\n  main:\n    extends: {file: other.yaml, service: main}\n",
        f'services:\n  main:\n    image: "{MAIN}"\n    image: "{JUDGE}"\n',
        "services: [bad]\n",
    ],
)
def test_unqualified_compose_images_are_explicit_refusals(tmp_path, compose):
    root = task(tmp_path)
    (root / "environment/docker-compose.yaml").write_text(compose)
    with pytest.raises(NativeLaunchRefused):
        native_task_images(root)


def test_separate_verifier_cannot_inherit_the_agent_image(tmp_path):
    root = task(tmp_path)
    with (root / "task.toml").open("a") as file:
        file.write('[verifier]\nenvironment_mode = "separate"\n')
    with pytest.raises(NativeLaunchRefused, match="verifier"):
        native_task_images(root)


def test_unrecognized_compose_filename_is_not_silently_ignored(tmp_path):
    root = task(tmp_path)
    (root / "environment/docker-compose.yml").write_text("services: {}\n")
    with pytest.raises(NativeLaunchRefused, match="compose"):
        native_task_images(root)


def test_task_control_file_symlinks_cannot_read_outside_bundle(tmp_path):
    root = task(tmp_path)
    original = (root / "task.toml").read_bytes()
    (root / "real.toml").write_bytes(original)
    (root / "task.toml").unlink()
    (root / "task.toml").symlink_to(root / "real.toml")
    with pytest.raises(NativeLaunchRefused, match="symlink"):
        native_task_images(root)


def test_missing_profile_file_is_unavailable_not_an_error(tmp_path):
    assert load_native_launch_registry(tmp_path / "absent.json").records == ()


@pytest.mark.parametrize(
    "text", ["invalid JSON", "{}", '{"schema_version":2,"records":[]}']
)
def test_malformed_operator_registry_refuses_without_empty_fallback(tmp_path, text):
    path = tmp_path / "native-launches.json"
    path.write_text(text)
    with pytest.raises(NativeLaunchRefused, match="registry"):
        load_native_launch_registry(path)


def test_valid_empty_operator_registry_loads(tmp_path):
    path = tmp_path / "native-launches.json"
    path.write_text('{"schema_version":1,"records":[]}')
    assert load_native_launch_registry(path).records == ()


@pytest.mark.parametrize(
    "source",
    [
        'environment = "not a table"\n',
        f'verifier = ["bad"]\n[environment]\ndocker_image = "{MAIN}"\n',
        f'[environment]\ndocker_image = "{MAIN}"\n'
        '[verifier]\nenvironment_mode = "unsupported"\n',
        f'[environment]\ndocker_image = "{MAIN}"\n'
        'extra_docker_compose_paths = ["other.yaml"]\n',
    ],
)
def test_malformed_or_uninspected_environment_declarations_refuse(tmp_path, source):
    root = task(tmp_path)
    (root / "task.toml").write_text(source)
    with pytest.raises(NativeLaunchRefused):
        native_task_images(root)


def test_symlinked_compose_parent_cannot_escape_task(tmp_path):
    root = task(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    (root / "environment").rmdir()
    (root / "environment").symlink_to(external, target_is_directory=True)
    with pytest.raises(NativeLaunchRefused, match="symlink"):
        native_task_images(root)
