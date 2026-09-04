from __future__ import annotations

import pytest
from harbor.environments.docker.docker import DockerEnvironment

from ge_core import harbor_plugin_shim as shim


def test_the_shim_declares_kernel_support_only_when_the_platform_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = DockerEnvironment.__dict__["_egress_control_kernel_support"]
    monkeypatch.setattr(DockerEnvironment, "_egress_control_kernel_support", original)

    monkeypatch.delenv(shim._EGRESS_KERNEL_SUPPORT_ENV, raising=False)
    assert shim._assume_egress_kernel_support() is False
    assert DockerEnvironment.__dict__["_egress_control_kernel_support"] is original

    monkeypatch.setenv(shim._EGRESS_KERNEL_SUPPORT_ENV, "assumed")
    assert shim._assume_egress_kernel_support() is True
    assert DockerEnvironment._egress_control_kernel_support() is True
