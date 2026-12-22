"""Install the main VM's release watcher and compose from applied metadata.

Verifies both, keeps a complete previous pair, and restores it on failure."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

COMPOSE = "ge-compose"
WATCHER = "ge-release-script"


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    """Run one command and return it for the caller to inspect."""
    return subprocess.run(command, capture_output=True, text=True, check=False)


def _metadata(instance: str, zone: str) -> dict[str, str]:
    """The VM's metadata items, as the same values startup installed."""
    done = _run(
        [
            "gcloud",
            "compute",
            "instances",
            "describe",
            instance,
            "--zone",
            zone,
            "--format=json",
        ]
    )
    if done.returncode != 0:
        raise SystemExit(f"cannot read {instance} metadata: {done.stderr.strip()}")
    items = yaml.safe_load(done.stdout).get("metadata", {}).get("items", [])
    return {item["key"]: item.get("value", "") for item in items}


def _verify(compose: str, watcher: str, work: Path) -> Path:
    """Validate both files before anything on the VM changes."""
    if not compose.strip() or not watcher.strip():
        raise SystemExit("metadata is missing ge-compose or ge-release-script")
    parsed = yaml.safe_load(compose)
    if not isinstance(parsed, dict) or "services" not in parsed:
        raise SystemExit("ge-compose is not a Compose file")
    script = work / "ge-release"
    script.write_text(watcher)
    done = _run(["bash", "-n", str(script)])
    if done.returncode != 0:
        raise SystemExit(f"ge-release-script fails bash -n: {done.stderr.strip()}")
    (work / "compose.yaml").write_text(compose)
    return work


def _remote_command() -> str:
    """The one swap-and-restart command, with restore on a failed restart."""
    return (
        "set -eu; "
        "previous=/opt/ge/runtime.previous; "
        'if [ -d "$previous" ]; then '
        'sudo cp -p "$previous/compose" /opt/ge/compose.yaml && '
        'sudo cp -p "$previous/watcher" /usr/local/bin/ge-release && '
        'sudo rm -rf "$previous" || '
        "{ echo 'cannot restore interrupted install' >&2; exit 1; }; fi; "
        'sudo install -m 0644 "$HOME/ge-compose.new" /opt/ge/compose.yaml.new; '
        'sudo install -m 0755 "$HOME/ge-release.new" /usr/local/bin/ge-release.new; '
        "sudo bash -n /usr/local/bin/ge-release.new; "
        "if sudo cmp -s /opt/ge/compose.yaml /opt/ge/compose.yaml.new && "
        "sudo cmp -s /usr/local/bin/ge-release /usr/local/bin/ge-release.new; then "
        "sudo systemctl is-active --quiet ge-release || "
        "{ sudo systemctl start ge-release && "
        "sudo systemctl is-active --quiet ge-release; } || exit 1; "
        "echo 'main-vm runtime already current'; exit 0; fi; "
        'restore() { sudo cp -p "$previous/compose" /opt/ge/compose.yaml && '
        'sudo cp -p "$previous/watcher" /usr/local/bin/ge-release && '
        "sudo systemctl restart ge-release || echo 'restore failed' >&2; }; "
        'if ! { sudo rm -rf "$previous.new" && sudo mkdir -p "$previous.new" && '
        'sudo cp -p /opt/ge/compose.yaml "$previous.new/compose" && '
        'sudo cp -p /usr/local/bin/ge-release "$previous.new/watcher" && '
        'sudo rm -rf "$previous" && sudo mv "$previous.new" "$previous"; }; '
        "then echo 'cannot save runtime backup' >&2; exit 1; fi; "
        "if ! sudo mv /opt/ge/compose.yaml.new /opt/ge/compose.yaml || "
        "! sudo mv /usr/local/bin/ge-release.new /usr/local/bin/ge-release; "
        "then restore; exit 1; fi; "
        "if sudo systemctl restart ge-release && "
        "sudo systemctl is-active --quiet ge-release; "
        "then sudo rm -rf \"$previous\"; echo 'main-vm runtime installed'; exit 0; fi; "
        "echo 'restart failed; restoring previous runtime' >&2; "
        "restore; exit 1"
    )


def install(instance: str, zone: str) -> int:
    """Install the metadata pair and return the remote command's status."""
    items = _metadata(instance, zone)
    root = Path(os.environ.get("RUNNER_TEMP", "."))
    work = root / f"ge-main-vm-runtime-{os.getpid()}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        work = _verify(items.get(COMPOSE, ""), items.get(WATCHER, ""), work)
        for local, remote in (
            (work / "compose.yaml", "ge-compose.new"),
            (work / "ge-release", "ge-release.new"),
        ):
            done = _run(
                [
                    "gcloud",
                    "compute",
                    "scp",
                    "--zone",
                    zone,
                    "--tunnel-through-iap",
                    "--quiet",
                    str(local),
                    f"{instance}:{remote}",
                ]
            )
            if done.returncode != 0:
                raise SystemExit(f"cannot upload {local.name}: {done.stderr.strip()}")
        done = _run(
            [
                "gcloud",
                "compute",
                "ssh",
                instance,
                "--zone",
                zone,
                "--tunnel-through-iap",
                "--quiet",
                "--ssh-flag=-oBatchMode=yes",
                "--command",
                _remote_command(),
            ]
        )
        if done.stdout:
            print(done.stdout, end="")
        if done.stderr:
            print(done.stderr, end="", file=sys.stderr)
        return done.returncode
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance")
    parser.add_argument("zone")
    args = parser.parse_args(argv)
    return install(args.instance, args.zone)


if __name__ == "__main__":
    sys.exit(main())
