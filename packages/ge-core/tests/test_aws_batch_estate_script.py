"""scripts/aws_batch_estate.py refuses a worker profile issued by another account."""

import configparser
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "aws_batch_estate.py"


def _load():
    spec = importlib.util.spec_from_file_location("aws_batch_estate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_worker_profile_refuses_credentials_from_another_account(tmp_path, monkeypatch):
    """Codex PR 248: ~/.aws/credentials may still hold the suspended account's key."""
    estate = _load()
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    config = configparser.RawConfigParser()
    config[estate.WORKER] = {
        "aws_access_key_id": "AKIAOLD",
        "aws_secret_access_key": "old",
    }
    with (home / ".aws" / "credentials").open("w") as file:
        config.write(file)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    # boto3.Session(profile_name=WORKER).client("sts").get_caller_identity()
    monkeypatch.setattr(
        estate.boto3,
        "Session",
        lambda **kwargs: SimpleNamespace(
            client=lambda name: SimpleNamespace(
                get_caller_identity=lambda: {"Account": "304104589301"}
            )
        ),
    )
    iam = SimpleNamespace(
        list_access_keys=lambda **kwargs: {"AccessKeyMetadata": []},
        create_access_key=lambda **kwargs: pytest.fail("must not mint a key"),
    )
    session = SimpleNamespace(client=lambda name: iam)
    with pytest.raises(SystemExit, match="304104589301"):
        estate.worker_profile(session, "076463784618")


def test_plan_only_never_applies_the_bootstrap_plan(tmp_path, monkeypatch):
    """Codex PR 248: on a fresh account `global --plan-only` still applied the
    bucket, user, policy and service-linked role through the local-state path."""
    estate = _load()
    module = tmp_path / "global"
    module.mkdir()
    (module / "backend.tf").write_text("terraform {}\n")
    monkeypatch.setattr(estate, "GLOBAL", module)
    calls: list[str] = []
    monkeypatch.setattr(
        estate, "terraform", lambda _module, _work, *args: calls.append(args[0])
    )
    monkeypatch.setattr(estate, "plan_summary", lambda *args, **kwargs: {})

    class Missing(Exception):
        pass

    def head_bucket(**kwargs):
        raise Missing()

    s3 = SimpleNamespace(
        head_bucket=head_bucket, exceptions=SimpleNamespace(ClientError=Missing)
    )
    work = tmp_path / "work"
    work.mkdir()
    estate.bootstrap_global(
        SimpleNamespace(client=lambda name: s3),
        "076463784618",
        "us-east-2",
        ["us-east-2"],
        work,
        plan_only=True,
    )
    assert "apply" not in calls
    assert "plan" in calls
    assert (module / "backend.tf").exists()


def test_a_partial_image_map_keeps_the_images_of_omitted_regions():
    """CodeRabbit (PR 248): a one-region --image-map erased every other region."""
    estate = _load()
    previous = {
        "us-east-2": {"images": {"runner": "sha256:aaa"}},
        "us-west-2": {"images": {"runner": "sha256:bbb"}},
    }
    image_map = {"us-east-2": {"runner": "sha256:ccc"}}
    assert estate.region_images(image_map, previous, "us-east-2") == {
        "runner": "sha256:ccc"
    }
    assert estate.region_images(image_map, previous, "us-west-2") == {
        "runner": "sha256:bbb"
    }
    assert estate.region_images(image_map, previous, "eu-west-1") == {}
