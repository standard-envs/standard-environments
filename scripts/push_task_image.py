"""Make a local-only task image pullable by a Batch VM (ticket 121).

    push   <local-ref> --registry <host>/<project>/<repo>
    record <local-ref> <registry-ref>

`push` refuses an image whose architecture the estate cannot run (the VMs
are amd64; a Mac builds arm64 by default -- cross-build with
`docker buildx build --platform linux/amd64 --push` and use `record`).
Both write one `environment_images` row: `reference` = the local name the
task uses, `repository@resolved_digest` = what the VM pulls. Submit-time
preflight (`ge_api.services.sandbox`) reads exactly that row.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys

import sqlalchemy as sa

from ge_api.db.session import dispose_engine, session_scope
from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.services.images import parse_reference
from ge_core.models.catalog import ImageDigestSource, ImageOrigin

AMD64 = "amd64"


def _run(*args: str) -> str:
    return subprocess.run(
        args, check=True, capture_output=True, text=True
    ).stdout.strip()


def registry_digest(registry_ref: str) -> str:
    out = _run(
        "docker",
        "buildx",
        "imagetools",
        "inspect",
        registry_ref,
        "--format",
        "{{json .Manifest}}",
    )
    return str(json.loads(out)["digest"])


async def record(local_ref: str, registry_ref: str) -> str:
    digest = registry_digest(registry_ref)
    repository, tag, host = parse_reference(registry_ref)
    if host is None:
        raise SystemExit(f"{registry_ref} names no registry host")
    _, local_tag, _ = parse_reference(local_ref)
    async with session_scope() as session:
        row = await session.scalar(
            sa.select(EnvironmentImage).where(
                EnvironmentImage.reference == local_ref,
                EnvironmentImage.resolved_digest == digest,
            )
        )
        if row is None:
            session.add(
                EnvironmentImage(
                    reference=local_ref,
                    repository=repository,
                    tag=tag or local_tag,
                    registry_host=host,
                    resolved_digest=digest,
                    digest_source=ImageDigestSource.REGISTRY_DIGEST,
                    image_origin=ImageOrigin.PLATFORM,
                )
            )
    return f"{repository}@{digest}"


def push(local_ref: str, registry: str) -> str:
    arch = _run(
        "docker", "image", "inspect", local_ref, "--format", "{{.Architecture}}"
    )
    if arch != AMD64:
        raise SystemExit(
            f"{local_ref} is {arch}; the Batch estate runs {AMD64}. Cross-build it: "
            f"docker buildx build --platform linux/{AMD64} -t {registry}/<name>:<tag> "
            "--push <context>, then `record`."
        )
    repository, tag, _ = parse_reference(local_ref)
    target = f"{registry}/{repository.rsplit('/', 1)[-1]}:{tag}"
    _run("docker", "tag", local_ref, target)
    subprocess.run(["docker", "push", target], check=True)
    return target


async def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_push = sub.add_parser("push")
    p_push.add_argument("local_ref")
    p_push.add_argument("--registry", required=True)
    p_rec = sub.add_parser("record")
    p_rec.add_argument("local_ref")
    p_rec.add_argument("registry_ref")
    args = parser.parse_args(argv)
    try:
        if args.command == "push":
            target = push(args.local_ref, args.registry)
            print(f"pushed {target}")
            mapped = await record(args.local_ref, target)
            print(f"mapped {args.local_ref} -> {mapped}")
        else:
            mapped = await record(args.local_ref, args.registry_ref)
            print(f"mapped {args.local_ref} -> {mapped}")
        return 0
    finally:
        await dispose_engine()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(None)))
