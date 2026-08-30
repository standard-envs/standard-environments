from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import litellm

schema = Path(litellm.__file__).parent / "proxy" / "schema.prisma"
prisma = Path(sys.executable).with_name("prisma")
subprocess.run([str(prisma), "generate", "--schema", str(schema)], check=True)
