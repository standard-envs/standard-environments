# Central sandbox image registry (ticket 232)

> Historical for AWS: the AWS Batch lane, its ECS puller token, the `ge-aws-registry`
> federation and the `aws-batch-runner` images were retired on 2026-10-02. The central
> registry itself, and the `ge-registry-puller` account (`infra/gcpbatch/registry_puller.tf`),
> stay.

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
A plan with either platform image requires both: a missing or null sidecar cannot
silently turn a runner cutover into a disabled estate. An empty new estate may
still provision infrastructure with no job definitions before images are supplied.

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

## Live acceptance — 2026-09-09

The additive GCP identity and AWS credential/runtime infrastructure was applied
in account `076463784618`, region `us-east-2`. The AWS runner is pinned to
`aws-batch-runner@sha256:6ec2967ded1cdcb63bf6efad0c28dff4375b84cd774b3e6414f9bd06e2546d3f`
in the central repository; the GCP runner release was unchanged.

An isolated database (`ge_dev_232_registry`) ingested a GCS-sourced AgencyBench
fixture with metadata/credential probes in both solution and verifier. The
provider-neutral image publisher recorded existing Artifact Registry digests;
no AWS image map was supplied. Fixture acceptance was set only in this isolated
database, so this proves image admission and execution, not the authoring review
workflow. The API readiness check agreed with submission.

The first run (`70e4372c-7c6b-4736-9e11-8a36aa39214d`) exposed the pre-DNAT
isolation bug described above and correctly failed without a score. After the
fix, `0dc4528c-3a04-4092-b9cf-a5e47c75bbb1` and
`d37f6678-cb15-4588-addc-a9c7892656a6` succeeded through agent and grader phases
on fresh hosts. Both phases blocked EC2 and ECS metadata access and found no
pull credentials in the task environment or Docker configuration. The first
successful trial recorded reward `0.8`, no exception; this is functional registry
acceptance, not a benchmark performance claim. Hosts terminated and reconcile
retired the per-job secrets.

The four pinned AMD64 images contain 1,933,248,093 unique compressed layer bytes.
This is logical payload, not measured network transfer or billed egress. Sampled
CloudWatch network totals omitted part of the short hosts' startup intervals;
final EC2 console counters were unavailable after host termination. Neither
partial capture is reported as complete pull bytes. A subsequent successful job, `81c2284f-b25c-4500-af01-c7a9bf7b078e`, captured
host mangle-table counters during execution: agent `i-03825a47881cacf11`
received 1,946,070,664 bytes and grader `i-011aa92b79d48dc80` received
1,944,743,593 bytes from bootstrap-resolved Artifact Registry/storage IPv4
addresses over HTTPS. Both started at zero and stabilized after pulls; the totals
include TLS/IP overhead and exceed the logical payload. They are scoped network
measurements, not billed egress. Both hosts terminated and reconcile retired
per-job secrets. Temporary instrumentation was removed from future launches.
The private ticket retains raw console samples and the delayed billing item.

Cloud Console Billing baseline, filtered to project and Artifact Registry:
September 8 internet egress North America to North America (SKU
`108E-9EAE-92D9`) was 1.54 GiB / $0.16. September 9 had no egress line at the
last observation; this is pending, not zero. AWS Cost Explorer's ECR storage
line (`USE2-TimedStorage-ByteHrs`) was $0.0004165085 on September 8 and
$0.001000264 so far on September 9, both provider-estimated. These are project
baselines, not charges attributable to the acceptance job. No billing export
was created or used.

**Cutover remains pending.** Main still consumes ECR images. The initial runtime
apply retired its old job-definition revisions; equivalent legacy revisions
were registered, the ignored main configuration updated to their ARNs, and the
idle main worker restarted. New definitions now retain previous revisions. ECR
and its permissions remain live until canonical consumers deploy this stack;
the final removal plan must not be applied beforehand. Future GCP plans must
include the new registry module/configuration to preserve its live identities.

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

The live runs above preceded the stricter task-binding admission check. They
prove the registry pull and isolation path; a fresh accepted version with pinned
digests is required to repeat end-to-end acceptance on this final policy.

Pinned central Dockerfile bases are staged directly from their manifest reference
even without a catalog row. Workload aliases cannot use the platform sidecar's
reserved name, including equivalent Docker Hub spellings; both admission and
direct runner submission enforce this before cloud work. During the transitional
CLI period, an explicit legacy digest overrides the previously configured central
image. A mixed central/legacy image pair never advertises an enabled estate.

The final estate layer removes the legacy digest flags entirely; it requires
explicit central image references for cutover and never silently ignores a legacy
flag. Its output enables an estate only when both central images are present.

Source inspection enforces the same reserved-name rule before building, including
standalone Dockerfile outputs and normalized Docker Hub aliases. This also guards
source builds reached directly through Harbor, outside API admission.
