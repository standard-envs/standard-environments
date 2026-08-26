from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_temporal_dev_refuses_unsupported_operating_system(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uname = fake_bin / "uname"
    uname.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ ${1:-} == -s ]]; then printf 'Darwin\\n'; "
        "else printf 'x86_64\\n'; fi\n"
    )
    uname.chmod(0o755)
    curl = fake_bin / "curl"
    curl.write_text("#!/usr/bin/env bash\nexit 9\n")
    curl.chmod(0o755)

    result = subprocess.run(
        ["bash", str(ROOT / "scripts/temporal-dev.sh")],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{fake_bin}:/usr/bin:/bin"},
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert result.stderr == "unsupported Temporal CLI operating system: Darwin\n"
