# Temporal server (GCP)

The open-source Temporal server that runs every evaluation job's workflow, the
job dispatcher, the housekeeping Schedules and the dataset workflows. One GCE VM
(`ge-dev-temporal`, `e2-standard-2`) runs all four server services as one process;
history and visibility live in the `temporal` and `temporal_visibility`
databases on `ge-dev-pg`. The design is ADR-0005 and
`okf/architectures/temporal-orchestration.md`; operations are
`okf/runbooks/temporal-server.md`.

| File | What it is |
|---|---|
| `release.toml` | pinned server, UI, CLI, Cloud SQL proxy and Tailscale artifacts, each with its sha256 |
| `config.yaml` | server config: 512 history shards (fixed for the cluster's life), the proxy on loopback, frontend on `:7233` |
| `dynamicconfig.yaml` | cache limits: 4096 workflows and 16 MB of events, each for 5 minutes, sized with `GOMEMLIMIT=5GiB` for the 8 GB VM |
| `ui.yaml` | web UI on `:8080`, default namespace `ge-dev` |
| `*.service` | systemd units: `cloud-sql-proxy`, `temporal-server`, `temporal-ui`, `tailscaled`, `tailnet-firewall` |
| `tls.sh` | the mTLS CA and server certificate in Secret Manager (`init`), and one client certificate per process (`client`); the client name `ca`, in any case, is refused; two `init` runs take turns through an etag-checked `tls_init` annotation on the CA key secret |
| `tailnet.nft` | the tailnet reaches the frontend on 7233 and nothing else |
| `provision.sh` | idempotent install or upgrade on the VM; a checksum mismatch stops it before install; a service restarts when its start files differ from those at its last start, so a run that was cut short is finished by the next |
| `grant_temporal.sql` | the migrator's grants on the two databases, plus the `btree_gin` extension visibility needs |

The VM, its service account, the IAM database user, both databases, a VPC that
admits only Google's IAP range, and the Tailscale key's Secret Manager home are
Terraform: `infra/control-plane/modules/temporal-server`, called from
`infra/control-plane/dev/temporal.tf`.

```bash
mise run control-plane:tf:plan            # expect only temporal-server resources
# merge it: Deploy's terraform job applies infra/control-plane/dev
# grants, once, as the migrator (see okf/runbooks/temporal-server.md)
mise run temporal:provision               # second run prints "no changes"
mise run temporal:tunnel                  # frontend on localhost:17233
```

The frontend requires a client certificate: `tls.sh init` once, then
`tls.sh client <name> <dir>` per process, as `okf/runbooks/temporal-server.md`
shows. The VM is on the tailnet as `ge-temporal` (key in
`ge-dev-temporal-tailscale-authkey`), and IAP reaches it too.
