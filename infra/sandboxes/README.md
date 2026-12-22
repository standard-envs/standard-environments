# infra/sandboxes: what sandboxes run on

Declares the network, firewall, accounts, signing key, output bucket and image repository
that sandboxes use. It starts no machine. A customer has root on a sandbox VM, so what
holds it in is this network and the fact that no VM carries a Google identity.

## Two projects

| Variable | Holds |
| --- | --- |
| `sandbox_project_id` | The network, the firewall and both service accounts; later the VMs, disks and images |
| `project_id` | The app's project. The signing key, the output bucket and the gateway's image repository stay here, so they outlive a suspended sandbox project. This root's state is here too, in `<project_id>-tfstate` under `sandboxes` |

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

Sandbox VMs carry the tag `sandbox`, and `sandbox-gateway-only` too when they may reach only
the gateway. The gateway machine carries `sandbox-gateway`. The rules are the table in
[`firewall.tf`](firewall.tf):

- Into a sandbox: SSH from the gateway's subnet. Nothing else, not even another sandbox.
- Into the gateway machine: its inside port from sandboxes, its outside port from Google's
  load balancers, and SSH through Google IAP.
- Out of a sandbox: the gateway's subnet and the internet, but no private address. With
  `sandbox-gateway-only`, the gateway's subnet alone.

Google's metadata server answers a VM whatever these rules say, with the project's own metadata
too, so never store a secret in the metadata of `sandbox_project_id`.

## Accounts

| Account | May |
| --- | --- |
| `se-sandbox-launcher` | Read machines, disks, images and operations, and use any image of the sandbox project. Create, change and delete only instances, disks and images whose name starts `se-sbx-`. Place a machine on the VM subnet. Read and write the output bucket |
| `se-sandbox-gateway` | Write logs and metrics, and pull from the `sandbox-gateway` repository |

The API's account (`api_service_account`) and `launcher_token_creators` act as the launcher with
tokens that last at most an hour; there is no key. The launcher cannot attach a service account
to a VM. The API's account is also the only one that signs with `ssh-ca`.

## Outputs

| Output | Names |
| --- | --- |
| `sandbox_project_id` | The sandbox project |
| `network`, `vms_subnetwork`, `gateway_subnetwork` | Full resource names, `projects/<project>/...` |
| `launcher_account`, `gateway_account` | The two accounts' emails |
| `gateway_repository` | Where the gateway's image is pushed |
| `ssh_ca_key_version` | The key version that signs SSH certificates |
| `outputs_bucket` | The bucket for saved files |
