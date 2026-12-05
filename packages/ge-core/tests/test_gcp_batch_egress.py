from __future__ import annotations

from pathlib import Path

from ge_core.gcp_batch.egress import sidecar_context_path, sidecar_local_name


def test_the_local_name_is_harbors_content_addressed_sidecar_name() -> None:
    name = sidecar_local_name()
    assert name.startswith("harbor-prebuilt:harbor-docker-egress-control-sidecar--")
    assert len(name.rsplit("--", 1)[1]) == 16
    # The platform is part of the hash: a VM is amd64, a laptop may not be.
    assert sidecar_local_name("linux/arm64") != name


_DOCKERFILE = Path(__file__).parents[3] / "images/egress-sidecar/Dockerfile"


def _copied_context_files() -> set[str]:
    """Harbor sidecar files our Dockerfile copies, read from its COPY lines."""
    sources: set[str] = set()
    for line in _DOCKERFILE.read_text().splitlines():
        if line.startswith("COPY "):
            words = [w for w in line.split()[1:-1] if not w.startswith("--")]
            sources.update(w.removeprefix("harbor-sidecar/") for w in words)
    return sources


def test_the_egress_sidecar_pins_its_direct_apt_packages() -> None:
    """A release rebuild must not float ca-certificates, curl or nftables."""
    text = _DOCKERFILE.read_text()
    for package, version in (
        ("ca-certificates", "CA_CERTIFICATES_VERSION"),
        ("curl", "CURL_VERSION"),
        ("nftables", "NFTABLES_VERSION"),
    ):
        assert f'{package}="${{{version}}}"' in text
        assert f"ARG {version}=" in text


def test_the_context_carries_the_files_our_image_copies() -> None:
    context = sidecar_context_path()
    copied = _copied_context_files()
    assert copied, "no harbor-sidecar COPY lines found"
    for name in copied:
        assert (context / name).is_file(), name


def test_our_image_copies_every_file_the_context_carries() -> None:
    context = sidecar_context_path()
    shipped = {
        str(path.relative_to(context))
        for path in context.rglob("*")
        if path.is_file()
        and path.name != "Dockerfile"
        and "__pycache__" not in path.parts
    }
    assert shipped == _copied_context_files()
