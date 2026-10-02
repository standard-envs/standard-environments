from __future__ import annotations

from ge_core.gcp_batch.egress import sidecar_context_path, sidecar_local_name


def test_the_local_name_is_harbors_content_addressed_sidecar_name() -> None:
    name = sidecar_local_name()
    assert name.startswith("harbor-prebuilt:harbor-docker-egress-control-sidecar--")
    assert len(name.rsplit("--", 1)[1]) == 16
    # The platform is part of the hash: a VM is amd64, a laptop may not be.
    assert sidecar_local_name("linux/arm64") != name


def test_the_context_carries_the_files_our_image_copies() -> None:
    context = sidecar_context_path()
    names = ("gost.yaml", "allowlist.txt", "entrypoint.sh", "bin/network-policy")
    for name in (*names, "bin/dns-snoop"):
        assert (context / name).is_file(), name
