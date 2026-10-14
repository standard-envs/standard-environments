"""Install agy 1.2.14, the build pinned for this machine, checked against its digest."""

import hashlib
import io
import platform
import tarfile
import urllib.request

BUILDS = {
    "arm64": {
        "url": (
            "https://github.com/google-antigravity/antigravity-cli/releases/d"
            "ownload/1.2.14/agy_cli_linux_arm64.tar.gz"
        ),
        "digest": (
            "sha256:3b40c3baab245b43a41007c1db64df51f5f162b6059fcc4a4504731f2"
            "689d301"
        ),
        "member": "antigravity",
    },
    "x86_64": {
        "url": (
            "https://github.com/google-antigravity/antigravity-cli/releases/d"
            "ownload/1.2.14/agy_cli_linux_x64.tar.gz"
        ),
        "digest": (
            "sha256:68cf4d221cb62e0289245439d3d37f599bdc8e0c4e1e3dae03f326463"
            "a0c26dc"
        ),
        "member": "antigravity",
    },
}

machine = platform.machine().lower()
build = BUILDS.get({"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine))
if build is None:
    raise SystemExit(f"no agy build is pinned for {machine}")
data = urllib.request.urlopen(build["url"], timeout=300).read()
algo, _, digest = build["digest"].partition(":")
if hashlib.new(algo, data).hexdigest() != digest:
    raise SystemExit("agy download does not match its pinned digest")
member = tarfile.open(fileobj=io.BytesIO(data)).extractfile(build["member"])
with open("/usr/local/bin/agy", "wb") as out:
    out.write(member.read())
