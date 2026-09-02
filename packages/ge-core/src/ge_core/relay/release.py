"""The pinned frp release users download (``infra/relay/frp-release.toml``)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

__all__ = ["FrpAsset", "FrpRelease", "load_frp_release", "pinned_frp_release"]

_MANIFEST = Path(__file__).resolve().parents[5] / "infra" / "relay" / "frp-release.toml"
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PLATFORM = re.compile(r"^(linux|darwin|windows)_(amd64|arm64)$")


@dataclass(frozen=True)
class FrpAsset:
    platform: str
    asset: str
    sha256: str
    url: str


@dataclass(frozen=True)
class FrpRelease:
    version: str
    published_at: str
    assets: MappingProxyType[str, FrpAsset]

    def binary_name(self, platform: str) -> str:
        return "frpc.exe" if platform.startswith("windows") else "frpc"


def load_frp_release(path: Path = _MANIFEST) -> FrpRelease:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    version = str(data["version"])
    template = str(data["url_template"])
    if not _VERSION.fullmatch(version):
        raise ValueError("frp release version must be exact x.y.z")
    if not template.startswith("https://github.com/fatedier/frp/releases/download/"):
        raise ValueError("frp release URL template must point at fatedier/frp")
    assets: dict[str, FrpAsset] = {}
    for platform, entry in dict(data["assets"]).items():
        asset = str(entry["asset"])
        digest = str(entry["sha256"])
        if not _PLATFORM.fullmatch(platform):
            raise ValueError(f"unknown frp platform {platform!r}")
        if not _SHA256.fullmatch(digest):
            raise ValueError(f"frp asset {asset} needs a sha256 digest")
        if asset not in (
            f"frp_{version}_{platform}.tar.gz",
            f"frp_{version}_{platform}.zip",
        ):
            raise ValueError(f"frp asset {asset} does not match {version}/{platform}")
        assets[platform] = FrpAsset(
            platform=platform,
            asset=asset,
            sha256=digest,
            url=template.format(version=version, asset=asset),
        )
    if not assets:
        raise ValueError("frp release manifest lists no assets")
    return FrpRelease(
        version=version,
        published_at=str(data["published_at"]),
        assets=MappingProxyType(assets),
    )


@lru_cache(maxsize=1)
def pinned_frp_release() -> FrpRelease:
    return load_frp_release()
