# infra/sandboxes: what sandboxes run on

Declares the network, firewall, accounts, signing key, output bucket, sandbox secret bucket,
image repository and event topic that sandboxes use. It starts no machine. A customer has
root on a sandbox VM, so what holds it in is this network and the fact that no VM carries a
Google identity.

## Two projects

| Variable | Holds |
| --- | --- |
| `sandbox_project_id` | The network, the firewall, both service accounts and the event topic; later the VMs, disks and images |
| `project_id` | The app's project. The signing key, the output bucket, the sandbox secret bucket and the gateway's image repository stay here, so they outlive a suspended sandbox project. This root's state is here too, in `<project_id>-tfstate` under `sandboxes` |

Both may name one project.

## How it is applied

Every release's Deploy applies this root, after `infra/gcpbatch`
(`infra/terraform-roots.toml`, [main VM runbook](../../okf/runbooks/main-vm.md)). Nobody applies it by hand.
Before the first apply:

- the sandbox project exists, uses the app's billing account, and the account beast's
  `gcloud` is signed in with owns it;
- the GitHub secret `TF_VAR_LAUNCHER_TOKEN_CREATORS` is set, as a list:
  `["user:owner@example.com"]`. Without it the plan fails.

To test without Google:

```
terraform -chdir=infra/sandboxes init -backend=false -input=false -lockfile=readonly
terraform -chdir=infra/sandboxes test -no-color
```

## What the network lets through

The rules are the table in [`firewall.tf`](firewall.tf). They use three tags: `sandbox` on
every sandbox VM, `sandbox-gateway-only` beside it on one that gets the stricter outbound rule,
and `sandbox-gateway` on the gateway machine.

Google's metadata server answers a VM whatever these rules say, with the project's own metadata
too, so never store a secret in the metadata of `sandbox_project_id`.

No machine on the network can send on TCP port 25, the port mail servers use between themselves.
Google blocks it by default but
[lifts that block](https://docs.cloud.google.com/firewall/docs/firewalls) for projects it judges
low risk, so this root denies it itself. The rule leaves ports 465 and 587, where mail providers
accept mail, as they were.

## Accounts

| Account | Who acts as it |
| --- | --- |
| `se-sandbox-launcher` | The API, when it manages sandboxes |
| `se-sandbox-gateway` | The gateway machine |

Their rights are the grants in [`accounts.tf`](accounts.tf), [`buckets.tf`](buckets.tf),
[`events.tf`](events.tf) and [`registry.tf`](registry.tf); the grant to sign with `ssh-ca` is in
[`kms.tf`](kms.tf). This root makes no key file for either account: `api_service_account` and
`launcher_token_creators` mint the launcher's short-lived tokens.

## Outputs

| Output | Names |
| --- | --- |
| `sandbox_project_id` | The sandbox project |
| `environment_name` | The environment label passed to sandbox resources |
| `network`, `vms_subnetwork`, `gateway_subnetwork` | Full resource names, `projects/<project>/...` |
| `launcher_account`, `gateway_account` | The two accounts' emails |
| `gateway_repository` | Where the gateway's image is pushed |
| `ssh_ca_key_version` | The key version that signs SSH certificates |
| `outputs_bucket` | The bucket for saved files |
| `sandbox_secrets_bucket` | The bucket for app keys a sandbox may use |
| `sandbox_events_subscriptions` | Each deployment's subscription to what happens to sandbox VMs ([`events.tf`](events.tf)) |
