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

## An alarm on what a sandbox VM sends

[`alarms.tf`](alarms.tf) emails the address the app's own alerts go to when one `se-sbx-` VM, a
sandbox or an image build, has sent more than a set number of bytes in 24 hours. Google measures
it outside the VM. The alarm stops nothing.

- The level is the GitHub secret `TF_VAR_SANDBOX_EGRESS_ALARM_BYTES`, in bytes, and is written
  nowhere in this repository. With no secret there is no alarm, and removing the secret removes
  the alarm at the next release.
- It counts one VM at a time, so many VMs each under the level stay quiet.
- Traffic to the gateway and saved files count too, as far as Google counts them.
- Google can take up to 240 seconds to show a point and 5.5 minutes more to evaluate it, so the
  email is minutes behind the traffic.
- To stop a VM sending, suspend it with the command in the email, and later run `gcloud compute
  instances resume` with the same flags. A `stop` or `delete` ends the sandbox and erases its
  disks. The app does not react to a suspend, and the sandbox still expires at its time.

### The stop level

A second policy publishes to the events topic when one `se-sbx-` VM passes the level in the
GitHub secret `TF_VAR_SANDBOX_EGRESS_STOP_BYTES`, in bytes, over the same 24 hours. The sandbox
worker is to stop that sandbox and keep its files. This root only sends the message. With no
secret there is no second policy, channel or grant.

- Set the level only after the app acts on this message. No deployment sets
  `GE_SANDBOX_EVENTS_SUBSCRIPTION` yet, so nothing reads it and no sandbox is stopped.
- Google sends the message again every 30 minutes while the incident stays open.
- The message names the VM in `incident.metric.labels.instance_name`, with
  `incident.resource.labels.instance_id` and `.zone`. Its
  `incident.policy_user_labels.ge-action`, which is `stop`, tells it from any other message.
- Google makes the account that publishes with the project's first Pub/Sub channel. If the first
  apply after the level is set fails on that grant, both policies are made all the same, and the
  next release's apply makes the grant. Deploy applies the roots one after another and stops at a
  failed one, so that release leaves the roots after this one unapplied until the next. Set the
  level when no other Terraform change is waiting.
- After the first real incident, check what no test can show: whether a repeat's
  `observed_value` is the amount now or when the incident opened, and what Google sends while the
  VM is suspended.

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
