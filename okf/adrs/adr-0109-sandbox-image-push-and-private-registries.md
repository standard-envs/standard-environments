---
type: adr
title: "ADR-0109: Sandbox image push and private registry pulls"
description: "Push sandbox images to public or user-owned private OCI registries with digest pinning, build-only kind=registry secrets, and one-time builder authentication through the gateway."
resource: "packages/ge-cli-core/src/ge_cli_core/sandbox_manifest.py"
tags:
  - adr
  - sandboxes
  - registry
  - secrets
  - cli
status: stable
timestamp: "2026-12-28"
sources:
  - "packages/ge-cli-core/src/ge_cli_core/sandbox_manifest.py"
  - "okf/adrs/adr-0090-sandboxes.md"
related:
  - "okf/adrs/adr-0083-combined-hosted-release.md"
  - "okf/adrs/adr-0090-sandboxes.md"
  - "okf/architectures/repo-sources.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1743/when-user-push-images-from-se-cli-we-push-to-hub-and-record-url"
---

# ADR-0109: Sandbox image push and private registry pulls

## Status

Accepted on 2026-12-28 for [STA-1743](https://linear.app/standard-environments/issue/STA-1743/when-user-push-images-from-se-cli-we-push-to-hub-and-record-url) (5-PR plan, Option A).

**Implementation status:** The public repository implements the optional `registry_secret` field and the CLI commands in items 1 and 5. Items 2–4 describe the corresponding hosted-service design.

## Context

Sandbox builder VMs run `docker build --pull` with no registry credentials, so `FROM` pulls work only for anonymous public images. Users need a CLI command (`se sandbox push`) to push a local `linux/amd64` image to a public or private registry and register it as a sandbox setup without storing credentials in manifests, build logs, or saved VM disks.

## Decision

1. **Optional `registry_secret` manifest field (PR 1, implemented here).**
   `SandboxSection` adds `registry_secret: _SecretName | None = Field(default=None, exclude_if=lambda value: value is None)`.
   Leaving unset values out of `model_dump()` and `model_dump_json()` keeps serialized manifests byte-identical for older servers that refuse unknown keys.
   `_SecretName` enforces identifier syntax and `validate_sandbox` runs `_check_text` across the dumped table, rejecting credential-shaped values without echoing them.

2. **Build-only `kind = "registry"` secrets (PR 2, target design).**
   Private registry credentials are stored in the existing `sandbox_secrets` table and `*-sandbox-secrets` KMS vault with `kind = "registry"`, non-empty `hosts`, and `header` / `value_format` set to `NULL`.
   Docker Hub hosts (`docker.io`, `registry-1.docker.io`, `index.docker.io`) normalize to `index.docker.io`, rendered under `"https://index.docker.io/v1/"` in Docker `config.json`.
   Runtime `choices()` and `boot_payload()` exclude `kind = "registry"` so credentials are never injected into running sandbox containers.
   In shared organizations, image builds resolve `registry_secret` as the build starter (`org_member:<org_id>` first, else `user:<started_by>`), never another member's personal secret, and freeze the chosen secret ID on `sandbox_images.registry_secret_bindings`.
   Both web Credentials and CLI secret listings render `kind = "registry"` as `"Builder pulls only"` / `"builder pulls only"`.

3. **One-time builder authentication through the gateway (PR 3, target design).**
   Builder VMs keep no Google service account and reuse the existing VPC firewall rule from `sandbox` VMs to the gateway inside listener (`8443`).
   When `registry_secret_bindings` is non-empty, the API refuses with `503` if `gateway_address` is unset, attaches explicit `can_ip_forward=False`, `se-gateway`, `se-image-id`, and a fresh 256-bit `se-build-token` in VM metadata, and records `builder_internal_ip` and `build_token_hash` when binding the winning VM.
   Before `docker build`, the startup script calls `POST /v1/build-auth` on the gateway, which forwards `X-SE-Image-Id`, `X-SE-Build-Token`, and peer IP `X-SE-Sandbox-Address` to `POST /api/internal/sandbox-gateway/build-auth`.
   The API locks `SandboxImage FOR UPDATE`, checks `state == "building"`, `finish_reason IS NULL`, `stopped_at IS NULL`, constant-time `build_token_hash`, matching `builder_internal_ip`, and `build_token_consumed_at IS NULL`, re-checks user, org membership, and non-revoked secret state, sets `build_token_consumed_at = now()`, and returns `{"auths": ...}` with `Cache-Control: no-store`.
   The startup script runs this fetch outside `$build_log` with `set +x`, writes `/run/se-build-auth/config.json` on host tmpfs (`umask 077`), passes `DOCKER_CONFIG=/run/se-build-auth` to `docker build --pull`, and removes `/run/se-build-auth` on exit or error so credentials never enter `/var/lib/docker`, the saved image, or `se-build:` logs.

4. **Edit-preserving image setup registration (PR 4, target design).**
   `POST /sandbox-setups/from-image` accepts `{name, image, size?, organization_id?, expected_revision_id?, registry_secret?}` (`extra="forbid"`), validates that `image` fits one `FROM` line, and verifies any `registry_secret` exists as a `kind = "registry"` secret whose pinned `hosts` contain the normalized image registry host.
   Updating an existing setup preserves manifest fields outside `Dockerfile`, optional `size`, and `registry_secret`, returning `409` for repo/multi-file setups or `expected_revision_id` mismatches.

5. **CLI push and registry secret commands with separate paid Build (PR 5, implemented here).**
   `se sandbox push` checks the local image is `linux/amd64`, pushes via the user's local Docker login, pins the canonical `repo@sha256:<64-hex>` digest, and registers the setup through `POST /sandbox-setups/from-image`.
   When `--registry-secret` is omitted, it performs an anonymous OCI v2 manifest `HEAD` check (handling anonymous Bearer token exchange) and refuses registration on `401`/`403` with `--published <digest> --registry-secret <NAME>` retry instructions, or, for a registry host with a port, a request to allow anonymous pulls.
   A failed digest check, anonymous check or registration after the push prints one `--published` command that retries registration without re-pushing image layers, and `se sandbox secret set-registry` stores credentials from stdin or a hidden prompt without echoing them.
   The paid Build step stays separate by default; `se sandbox push` instructs the user to build the setup before launching.

## Alternatives considered

- **SE-hosted private Artifact Registry (Option B).** Artifact Registry IAM is repository-level only (no per-package conditions), so safe multi-tenant hosting requires per-workspace repositories outside Terraform or a new authenticated OCI reverse proxy plus recurring storage billing and garbage collection. Deferred unless customers request zero-external-registry hosting.
- **Routing builder pulls through the gateway web proxy (`8444`).** OCI registries use multi-hop Bearer token exchange and signed blob redirects, and builder VMs do not run `se-relay` or trust the proxy CA. Host-tmpfs `DOCKER_CONFIG` via one-time `/v1/build-auth` works natively with Docker and BuildKit.

## Consequences

- Zero new GCP resources, Terraform changes, or recurring storage billing are required.
- Private `FROM` base images also work for folder-upload and GitHub-repository Dockerfiles when `registry_secret` is set.
- Known limitations: short-lived cloud registry tokens (such as 12-hour AWS ECR passwords) require rotation; a single `registry_secret` covers one registry credential per setup; a transient VPC drop after `/v1/build-auth` commits `build_token_consumed_at` fails that build attempt cleanly without allowing token replay.
