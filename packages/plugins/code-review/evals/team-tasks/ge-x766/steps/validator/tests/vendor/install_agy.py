"""Install agy 1.4.2, the build pinned for this machine, checked against its digest."""

import hashlib
import io
import platform
import tarfile
import urllib.request

USER_AGENT = "pinned-cli-fetch/1.0"
BUILDS = {
    "arm64": {
        "url": (
            "https://github.com/google-antigravity/antigravity-cli/releases/d"
            "ownload/1.4.2/agy_cli_linux_arm64.tar.gz"
        ),
        "digest": "sha256:08dd4a2ca52d531fef1dfae4ec2fbafcd56342bfa694c8193a60da2b26fb1898",
        "member": "antigravity",
    },
    "x86_64": {
        "url": (
            "https://github.com/google-antigravity/antigravity-cli/releases/d"
            "ownload/1.4.2/agy_cli_linux_x64.tar.gz"
        ),
        "digest": "sha256:6395837ac0e193dd3fe50f1228e1c4aea345ca99636d54404ab7e74397d4091c",
        "member": "antigravity",
    },
}

machine = platform.machine().lower()
build = BUILDS.get({"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine))
if build is None:
    raise SystemExit(f"no agy build is pinned for {machine}")
request = urllib.request.Request(build["url"], headers={"User-Agent": USER_AGENT})
data = urllib.request.urlopen(request, timeout=300).read()
algo, _, digest = build["digest"].partition(":")
if hashlib.new(algo, data).hexdigest() != digest:
    raise SystemExit("agy download does not match its pinned digest")
member = tarfile.open(fileobj=io.BytesIO(data)).extractfile(build["member"])
with open("/usr/local/bin/agy", "wb") as out:
    out.write(member.read())
