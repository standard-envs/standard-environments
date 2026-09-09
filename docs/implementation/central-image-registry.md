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
A delayed billing export is pending evidence, not a zero-dollar assertion.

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

The live isolation probe found that ECS redirects `169.254.170.2` to its host
credential listener before the filter-table Docker chain. Bootstrap therefore
drops link-local traffic from Harbor bridges in raw `PREROUTING`, before DNAT.
`infra/awsbatch/tests/registry_metadata_isolation.sh` reproduces this path in
independent Linux network namespaces: the former rule fails; the new rule blocks
the task bridge while preserving the trusted runner's `docker0` access.

Job-definition updates retain earlier revisions (`deregister_on_new_revision =
false`) because other workers can still hold their exact ARNs. Retirement must
wait for those consumers to move; an idle estate alone does not prove cutover.

### Admission and task-version identity

AWS admission accepts only regions listed in the registry configuration's
`authorized_regions`. Terraform derives that list from the phase roles in the
federation trust; older configurations default to the deployed `us-east-2` estate.
Adding an estate to AWS configuration does not expand federation trust.

Mutable image aliases resolve only through that accepted task version's
`TaskEnvironmentImage` bindings. An unrelated newer catalog row cannot replace
the pinned image, and ambiguous or missing bindings refuse admission. A historical
local-image binding is not proof of the subsequently published registry image:
publish and review a new version carrying the explicit central `repository@digest`
reference before admitting it. Publishing a global alias alone does not repair
an accepted version. Existing accepted task rows are never silently relinked.

Both single-job and grouped submissions check mapped and embedded digests with
the registry liveness probe before freezing the manifest. Deleted images refuse
admission before capacity acquisition. On-demand Dockerfile builds retain the
GE-265 execution path; optional catalog base-image mappings are task-scoped too.

Pinned central Dockerfile bases are staged directly from their manifest reference
even without a catalog row. Workload aliases cannot use the platform sidecar's
reserved name, including equivalent Docker Hub spellings; both admission and
direct runner submission enforce this before cloud work. During the transitional
CLI period, an explicit legacy digest overrides the previously configured central
image. A mixed central/legacy image pair never advertises an enabled estate.

Source inspection enforces the same reserved-name rule before building, including
standalone Dockerfile outputs and normalized Docker Hub aliases. This also guards
source builds reached directly through Harbor, outside API admission.
