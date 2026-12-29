# infra/sandboxes: what sandboxes run on

Declares the network, firewall, accounts, signing key, output bucket, sandbox secret bucket,
image repository and topics that sandboxes use. It starts no machine. A customer has
root on a sandbox VM, so what holds it in is this network and the fact that no VM carries a
Google identity.

## Two projects

| Variable | Holds |
| --- | --- |
| `sandbox_project_id` | The network, the firewall, both service accounts and the topics; later the VMs, disks and images |
| `project_id` | The app's project. The signing key, the proxy CA secret, the output bucket, the sandbox secret bucket and the gateway's image repository stay here, so they outlive a suspended sandbox project. This root's state is here too, in `<project_id>-tfstate` under `sandboxes` |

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
[`events.tf`](events.tf), [`build_events.tf`](build_events.tf) and [`registry.tf`](registry.tf); the
grant to sign with `ssh-ca` is in [`kms.tf`](kms.tf). This root makes no key file for either
account: `api_service_account` and `launcher_token_creators` mint the launcher's short-lived tokens.

## Shared host image bake

The dedicated sandbox baker (`baker_account`, created in `infra/control-plane/dev`
as `ge-dev-sandbox-baker`) and, during the Cloud Run job rollout, the release
deployer can manage `se-sbx-bake-*` VMs and disks on the VM subnet and create,
read and update images named `sandbox-base-auto-*`. Project-wide bake reads cover
image family lookup and zonal and global operations. Both accounts read the SSH CA
public key, create, read and delete recipe objects under `bake/` in the outputs
bucket, and sign recipe URLs only as themselves.

Both accounts can pull from `se-sandbox-host-bake-events`. The subscription
receives the same sandbox VM lifecycle entries as the application subscriptions
on `se-sandbox-events`. The full subscription name reaches the main VM as
`ge-sandbox-bake-events-subscription` and the `ge-sandbox-base-bake` Cloud Run job
after the control-plane root reads the applied sandboxes output.

## A sandbox build's log

[`build_events.tf`](build_events.tf) declares a log sink, a topic and one subscription per
deployment for what a sandbox image build prints. The sink passes a serial port 1 line only when it
comes from an `se-sbx-build-` VM and starts with `se-build:`, because other console lines name the
zone and project. So a builder's output passes only if its VM has serial port logging on and it
writes each line to the serial port with that marker first. Each deployment's subscription gets
every builder's lines.

## Proxy certificate authority

The gateway core (UID 65532) reads the proxy CA from the Secret Manager
secret `ge-sandbox-proxy-ca` in the app project. The `proxy_ca_secret` output names that
secret without a version; the gateway appends `/versions/latest` itself. The gateway
template passes the name in `GE_SANDBOX_PROXY_CA_SECRET`, and Terraform stores no version.
The gateway's service account reads this one secret, so code on the internet-facing
gateway can read the CA private key and mint certificates sandboxes trust; the grant
covers that one secret only. The gateway refuses to start while the secret has no
readable version, so the version comes before the gateway:

1. Let Deploy apply this root with `gateway_enabled = true` (the committed value in
   `identity.auto.tfvars`); the secret then exists with no version, and no gateway VM
   starts while `SANDBOX_GATEWAY_PROJECT` is unset.
2. Run the subshell below once with `<project_id>` replaced by the app project. It keeps
   the key in a private temporary directory, sends the key and certificate to Secret
   Manager, prints nothing, and deletes the directory when the subshell exits. Run it
   once: running it again adds another version and rotates the CA, so sandboxes that
   already booted keep the old certificate and stop trusting the proxy.
3. Roll out a gateway image that supports both roles using the
   [main VM runbook](../../okf/runbooks/main-vm.md#sandbox-gateway-rollouts).
   The proxy (UID 65533) fetches the CA from core over `127.0.0.1:8082` using a
   per-boot token. Its service requires the host firewall before it starts.
   Startup masks Debian's generic `nftables.service` because restarting it would
   flush the gateway rules. The dedicated unit is `se-gateway-proxy-firewall.service`.
   Before enabling the gateway services, the startup script runs
   `nft -c -f /etc/se-gateway/proxy-egress.nft`. If the check fails, look for
   the nftables error in the startup script log.
   See [ADR-0090](../../okf/adrs/adr-0090-sandboxes.md#web-proxy) for the egress rules.

```sh
(
  set -euo pipefail
  umask 077
  mkdir -p "${HOME}/.cache"
  tmp="$(mktemp -d "${HOME}/.cache/ge-sandbox-proxy-ca.XXXXXX")"
  trap 'rm -rf "$tmp"' EXIT
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$tmp/ca.key"
  openssl req -x509 -new -key "$tmp/ca.key" -out "$tmp/ca.crt" -days 3650 \
    -subj "/CN=ge-sandbox-proxy-ca" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign"
  cat "$tmp/ca.key" "$tmp/ca.crt" |
    gcloud secrets versions add ge-sandbox-proxy-ca --project <project_id> --data-file=- >/dev/null
)
```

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

## Outputs

| Output | Names |
| --- | --- |
| `sandbox_project_id` | The sandbox project |
| `environment_name` | The environment label passed to sandbox resources |
| `network`, `vms_subnetwork`, `gateway_subnetwork` | Full resource names, `projects/<project>/...` |
| `launcher_account`, `gateway_account` | The two accounts' emails |
| `gateway_repository` | Where the gateway's image is pushed |
| `proxy_ca_secret` | The Secret Manager resource holding the gateway's proxy CA |
| `ssh_ca_key_version` | The key version that signs SSH certificates |
| `outputs_bucket` | The bucket for saved files |
| `sandbox_secrets_bucket` | The bucket for app keys a sandbox may use |
| `sandbox_events_subscriptions` | Each deployment's subscription to what happens to sandbox VMs ([`events.tf`](events.tf)) |
| `sandbox_bake_events_subscription` | The sandbox host baker's (and, during rollout, release deployer's) pull subscription on the sandbox VM event topic ([`events.tf`](events.tf)) |
| `sandbox_build_log_subscriptions` | Each deployment's subscription to sandbox builds' log lines ([`build_events.tf`](build_events.tf)) |
