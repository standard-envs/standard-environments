# Central sandbox image registry (ticket 232)

## Credential design checkpoint

Every workload image, including the AWS runner and Harbor egress sidecar, comes
from `us-east1-docker.pkg.dev/general-envs-poc-20260824/ge` by digest. ECS remains
the AWS execution substrate. No provider image mirror is part of the final design.

The two pull sites have separate credential delivery paths:

- ECS reads a short-lived puller token from `ge/registry/awsbatch/us-east-2`
  using a dedicated execution role. The phase roles cannot read this secret.
- The trusted runner obtains ECS phase-role credentials from boto3 and supplies
  them to Google's AWS WIF exchange. The federation provider accepts only the
  agent and grader roles, impersonating a repository-reader service account.
  The runner logs Docker in before staging task and sidecar images. No host
  metadata access, private key, proxy, or credential helper daemon is required.

The worker uses keyless ADC and impersonates that same puller account; its own
Google access token is never published to AWS. Service-account key credentials
are rejected, including when nested under an impersonated credential. Local
acceptance requires authorized user ADC; production uses attached workload
identity. Existing GCP Batch service-account JSON configuration is not evidence
that this prerequisite has been met.

The worker reads expiry under a PostgreSQL transaction advisory lock shared
across worker processes. It refreshes with under 20 minutes remaining, rejects
new tokens with under 10 minutes remaining, and checks at readiness, reconcile,
and immediately before Batch submission. Mint/write failures preserve the old
secret. Reconcile failures are recorded without blocking retirement cleanup.
Already queued Batch jobs can start during a worker outage: expiry can cause a
real pull failure, handled as a startup failure, never a successful run.

Terraform stores only the registry secret's identity. The worker stores token
values directly in Secrets Manager; tokens never enter plans, Terraform state,
command arguments, logs, job manifests, or task-container mounts.

## Rollout and evidence

The runtime layer requires the central registry configuration. Existing frozen
image mappings remain immutable job evidence. The final layer removes ECR resources,
permissions, image-map configuration, and mirroring tooling after old jobs drain.
Historical image digests and run evidence remain historical records.

Fresh hosts must complete one accepted task through both phases using only
Artifact Registry workload images. Record pull bytes per host, immutable image
references, task-network credential isolation, phase result evidence and host
termination. Record actual daily GCP egress billing and the replaced ECR storage
line separately from compressed layer sizes and network traffic measurements.
Use the Cloud Console Billing report filtered to this project and Artifact
Registry, grouped by date and SKU. No billing export is required. A delayed
billing charge is pending evidence, not a zero-dollar assertion. Task datasets
remain on GCS; registry consolidation does not move them.

## Review

The ECS execution role is distinct from `jobRoleArn`. The sidecar is staged by
the runner, not an ECS task-definition container. The metadata hop limit alone
does not prove task credential isolation; acceptance must probe both EC2 and ECS
metadata endpoints from the task container. No deployment or live-run acceptance
is claimed by the initial credential-plumbing commit.

## Runtime configuration

Export the GCP `aws_registry` Terraform output as a JSON file, then pass it to
`aws_batch_estate.py outputs --registry-config <file>`. Register the new platform
images with `plan --runner-image <AR digest> --egress-sidecar-image <AR digest>`.
Build the AWS runner with `--provider awsbatch --repository aws-batch-runner`
and a unique release tag, leaving the GCP runner's release tag untouched.

Readiness validates the same registry configuration that submission uses.
Submission resolves aliases from registry-digest catalog rows and freezes them
in `JobSandboxImage`; the runner never consults an operator-maintained image map.
An embedded central digest is staged directly without attempting to Docker-tag
a digest as an alias. Grader placement retains the original image references.

The host security group already permits outbound traffic; DNS names in the
`registry_pull_hosts` Terraform output describe the pull path, not security-group
DNS enforcement. Harbor's task network policy gains no registry permission.
Bootstrap blocks link-local credential endpoints from Harbor's user-defined
Docker bridges while allowing the trusted ECS runner's ordinary bridge path.
The live isolation probe remains required; no proxy or new sandbox egress grant
is introduced.

## Estate cutover

Apply the credential and runtime layers first, retaining the old ECR repository
while existing jobs drain. Supply both central platform-image references
explicitly on the first estate plan. An implicit plan against old ECR outputs
refuses to proceed, preventing an accidental removal of the job definitions.

After fresh-host acceptance, apply the final estate layer: it removes the ECR
repository, all host/phase/worker ECR permissions, the mirror script and CLI
inputs. The host retains only the ECS registration/telemetry and logging
permissions from the former managed policy. Export configuration again; legacy
regional `images` fields are rejected. Frozen image references on historical
jobs remain evidence and are not rewritten. A nonempty ECR repository is not
force-deleted by Terraform: inventory it and drain all consumers before its
separate destructive cleanup.

The live isolation probe found that ECS redirects `169.254.170.2` to its host
credential listener before the filter-table Docker chain. Bootstrap therefore
drops link-local traffic from Harbor bridges in raw `PREROUTING`, before DNAT.
`infra/awsbatch/tests/registry_metadata_isolation.sh` reproduces this path in
independent Linux network namespaces: the former rule fails; the new rule blocks
the task bridge while preserving the trusted runner's `docker0` access.

Job-definition updates retain earlier revisions (`deregister_on_new_revision =
false`) because other workers can still hold their exact ARNs. Retirement must
wait for those consumers to move; an idle estate alone does not prove cutover.
