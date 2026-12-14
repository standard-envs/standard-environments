---
type: architecture
title: "Review runners on GCP Batch"
description: "How a queued review job on GitHub gets its own one-job Actions runner on a Batch VM in our project: the webhook route, the per-job binding, the runner image and the VM's account."
resource: "services/api/src/ge_api/services/review_runners.py"
status: draft
tags: [code-review, github-actions, gcp-batch, security]
timestamp: "2026-11-16T12:00:00Z"
sources:
  - resource: "services/api/src/ge_api/services/review_runners.py"
  - resource: "services/api/src/ge_api/services/github_webhooks.py"
  - resource: "services/api/src/ge_api/routers/review_runners.py"
  - resource: "web/src/app/api/github/review-runners/route.ts"
  - resource: "images/review-runner/Dockerfile"
  - resource: "images/review-runner/entrypoint.sh"
  - resource: "infra/control-plane/dev/review_runners.tf"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/client.py"
  - resource: "services/worker/src/ge_worker/schedules.py"
related:
  - "okf/architectures/code-review-plugin.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/main-vm.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/review_runners.py"
  - "services/api/src/ge_api/services/github_webhooks.py"
  - "services/api/src/ge_api/routers/review_runners.py"
  - "services/api/tests/test_review_runners.py"
  - "services/api/tests/test_review_runner_relaunch.py"
  - "services/api/tests/test_review_runner_sweep.py"
  - "web/src/app/api/github/review-runners/*.ts"
  - "images/review-runner/*"
  - "infra/control-plane/dev/review_runners.tf"
  - "infra/control-plane/dev/tests/review_runners.tftest.hcl"
  - "packages/ge-core/tests/test_review_runner_access.py"
---

# Review runners on GCP Batch

A GitHub Actions job whose `runs-on` carries both `self-hosted` and `review` runs on a VM in our GCP project. The API starts one VM for each such job when GitHub queues it and deletes it when the job ends. The workflow file, its steps, its secrets and what it posts are GitHub's as before; only the machine is ours. A fork's pull request queues no such job only while the repository's setting for fork pull request workflows stays off ([TM-37](security-threat-model.md)).

Both review workflows ask for these labels (2026-11-16): the `review` job of `code-review.yml`, which `code-review-base-change.yml` also calls, and of `open-code-review.yml`. Their steps, secrets and posts are unchanged; only `runs-on` moved off `ubuntu-latest`. Without the App installed on this repository, no delivery reaches the route and a `review` job waits for a runner until GitHub gives up on it; the first run on 2026-11-16 was served, so the install was in place.

A review card set to Off in Settings, Plugins is read inside the job, so an Off card still starts one VM per pull request, as it started one hosted machine before; the job then ends green with no review and the VM is deleted.

## Flow

1. GitHub queues the job and the GitHub App `standardenvs-review-runners` sends a `workflow_job` delivery to `POST /api/github/review-runners`.
2. The web route (`web/src/app/api/github/review-runners/route.ts`) is outside the AuthKit matcher, because GitHub calls with a signature and no session. It refuses a body over 256 KiB, forwards the raw bytes with `X-Hub-Signature-256` and `X-GitHub-Event` to the API's `/github/review-runners`, and returns the API's status with an empty body, or 503 when the API is unreachable.
3. The API route checks the signature with `github_webhooks.signature_matches` (HMAC-SHA256 of the raw body under the App's webhook secret) and reads the job: its id, repository, installation, labels and the runner GitHub gave it.
4. For `queued`, `launch` asks GitHub whether the job still waits, asks for a just-in-time runner configuration named `review-runner-<job id>` carrying the job's own labels, and creates a Batch job of the same name with the configuration in `RUNNER_JIT_CONFIG`. If Batch still holds that job id from an earlier VM that is being deleted, the runner is removed and the delivery fails with 500, like any Batch refusal. If GitHub already holds the runner's name (409), the delivery answers 200 while that runner's Batch job is queued, scheduled or running, 500 when it has no Batch job, and 500 when the Batch job can no longer run this job (it failed, was cancelled, succeeded on another job, or is being cancelled or deleted); it removes nothing, and the relaunch step clears it ([A lost delivery](#a-lost-delivery)). After the VM is created the API asks GitHub once more whether the job has ended. A job cancelled meanwhile has its idle runner removed and its VM deleted. A job that another runner took (possible when jobs share labels) keeps its runner, which then serves the job whose runner that was. A cancel that lands after that check leaves the VM until its 65-minute limit.
5. Batch starts a VM, the container's entrypoint starts the runner with that configuration, the runner takes its job, runs it and exits, and Batch deletes the VM.
6. For `completed`, `retire` deletes the Batch job of the runner that ran the job. A job that left the queue without a runner (a newer push cancelled it) has its unused runner removed from GitHub first, then its Batch job deleted. A runner GitHub lists as `busy`, or refuses to delete with 422, keeps its VM. If the Batch delete fails after the runner was removed, the VM is left with no runner, and the relaunch step deletes it ([A lost delivery](#a-lost-delivery)).

The route keeps no state and reads nothing on a timer; a delivery GitHub never made, or one that started nothing, is recovered by the worker's relaunch step ([A lost delivery](#a-lost-delivery)). Each delivery gets one installation token, scoped to the delivery's repository with `administration: write` and `actions: read`, and a relaunch pass gets one such token for each repository it reads.

## One runner, one job

GitHub gives a waiting job to any idle runner that has all of the job's labels. The runner is registered with exactly the labels the job asked for, so a workflow that adds a label naming its run keeps the runner for itself. Both review workflows say:

```yaml
runs-on: [self-hosted, review, "review-${{ github.run_id }}-${{ github.run_attempt }}"]
```

Without the third label the runners form a pool. A runner left over from a cancelled job could then take a later job near the end of its 65 minutes and be deleted mid-review.

`code-review-base-change.yml` calls `code-review.yml`, and a called workflow reads the caller's `github` context, so its label carries the base-change run's own id and attempt. Each run has one `review` job and its own id, so no two runs share a label, and a re-run gets a new attempt number and so a new runner. `test_review_workflows_run_on_the_review_runners_with_a_per_run_label` fails when either workflow drops the labels in `LABELS` or the per-run label.

## What the route answers

| Delivery | Answer | Effect |
| --- | --- | --- |
| Any, while one of the five settings below is unset | 404 | None |
| Signature missing or not GitHub's | 401 | None; GitHub and Batch are not called |
| `queued` with both labels, job still waiting | 202 | One runner registered, one Batch job created |
| `queued` again, or after the job started or ended | 200 | None: the job no longer waits, or GitHub already holds the runner's name (409) and its Batch job is queued, scheduled or running |
| `queued` again while GitHub holds the runner's name and Batch has no job for it | 500 | None; nothing is removed or started, and the relaunch step clears the runner and starts the job |
| `queued` again while GitHub holds the runner's name and its Batch job can no longer run this job (failed, cancelled, succeeded on another job, or being cancelled or deleted) | 500 | None; nothing is removed or started, and the relaunch step clears the runner and starts the job |
| `queued` while Batch still holds the job id | 500 | The runner is removed; no VM starts |
| `queued` for a job cancelled while its VM was created | 200 | The idle runner is removed and the VM deleted |
| `completed` with both labels | 200 | The runner's Batch job is deleted |
| Another event, another action, or other labels | 200 | None |

A 404 on the `queued` delivery's job read means GitHub names no such job for this installation, so the delivery is skipped with 200 and nothing starts; any other GitHub error on that read, or a refused installation token, still fails the delivery. The relaunch pass reaches the same read through `launch`, so a 404 there skips that job without an entry in the pass's error list; other errors still land there. The read after the VM is created (`ended`) is not covered: a 404 there still fails the delivery.

If Batch refuses the job, the runner is removed from GitHub and the delivery fails with 500. If that removal fails too, the API logs `review runner <name> has no VM and stays registered` and the delivery still reports Batch's error. A redelivery of that event then finds the runner's name taken with no Batch job, fails with 500 and starts nothing, because the API cannot tell that leftover from a launch another delivery is still making. A Batch job that can no longer run this job (it failed, was cancelled, succeeded on another job, or is being cancelled or deleted) fails the redelivery the same way, since nothing will run it. GitHub does not send a failed delivery again; the relaunch step clears that runner and starts the job ([A lost delivery](#a-lost-delivery)), and until then re-running the job also starts it (a new attempt gets a new runner).

The route does its work before it answers, so GitHub's delivery log shows whether a runner started. The web relay and GitHub both stop waiting after 10 seconds; a start slower than that is logged by GitHub as failed even when the VM does start.

The route serves every repository the App is installed on. Until 2026-11-18 that was this repository alone; it is also installed on `harbor-workspace`, `deep-alert-triage`, `teleprompter` and (2026-11-20) `macmanage`, each of which runs its own copy of the two review plugins in its `plugins/` folder ([Other repositories](code-review-plugin.md)). This repository's Actions access is `none` (set 2026-11-19), so none of them calls its actions. An installed repository whose workflows ask for none of these labels starts nothing. The one-job configuration is in the Batch job's plain environment until the job is deleted, readable by project members who can read Batch jobs: Batch's secret variables name Secret Manager versions, and the VM's account reads no secret.

## A lost delivery

GitHub sends a job's `queued` delivery once. From 2026-11-23 02:39 to 2026-11-24 09:00, 90 of 1,025 review jobs waited ten minutes or more with no runner, and none of them had a registered runner, so each lost launch ended before a runner and a VM both existed. Why the deliveries were lost is not known: reading that needs the App's delivery log, which is the principal's.

The worker's single reconcile loop (`remote-lane-reconcile`) recovers them via `JobService.relaunch_review_runners` inside `_reconcile_steps` after `remote_lanes`. When any of the five settings below or the Batch lane's project/region is unset (the same check that keeps the route answering 404), the step returns `0` immediately with no client calls; when configured, each pass (`relaunch_waiting`) does the following:

- It lists each installation of the App that is not suspended (a suspended one mints no token), the repositories each covers, then in each repository the workflow runs GitHub reports as `queued` or `in_progress`. A run whose first job finished is in progress while its review job waits.
- It skips a run that lists no pull request. GitHub lists on a run each open pull request whose head branch or SHA matches the run's, so a job is relaunched when its run's head branch or SHA has an open pull request. A job whose pull request closed or merged with no other open one on that head is left alone, and GitHub drops it after 24 hours. A closed pull request whose head another open pull request shares still has its job relaunched, as its own lost `queued` delivery would have launched it: the filter skips dead jobs to save their cost and makes no promise about pull request state. A run on a pull request from a fork lists none either, so its review job is not recovered; with fork pull request workflows off ([TM-37](security-threat-model.md)) such a run on this repository asks for no review runner. Both review workflows cancel a run when the pull request gets a newer push, so a job still waiting is its pull request's newest.
- It launches each job that carries both labels, still waits and was queued more than `RELAUNCH_AFTER` (five minutes) ago, through the same `launch` the route uses. On 2026-11-24, 167 served jobs started a median 1.8 minutes and at most 3.4 minutes after queueing.
- A runner name GitHub already holds is handled first. If its Batch job is missing or can no longer run the job, the pass removes the idle runner. With no Batch job left it launches the job in the same pass. Otherwise it deletes the Batch job, and a later pass launches once Batch frees the id. A Batch job left holding the id after `launch` took its own runner back (a late delivery's VM) is deleted the same way. Before deleting, the pass checks that no runner holds the name again: a late delivery can register the freed name and create its own VM under the id, and that VM is left to serve the job. A busy runner, or a Batch job that is queued, scheduled or running for a held runner, is left alone.
- It retires each idle runner whose job has completed, removing the runner and deleting its Batch job. That covers a `completed` delivery that was lost or found nothing to remove. Anyone who administers an installed repository can name a runner, so only the exact name `launch` gives, `review-runner-<job id>` with no padding or sign, is read as a job, and a name whose number is no job in that repository (GitHub answers 404) is skipped.
- It deletes each review VM left with no runner. Before reading GitHub, it lists the Batch jobs labelled `ge-purpose=review-runner`. Since 2026-11-24 each also carries `ge-installation`, the App installation whose runner it runs. For each installation whose every repository's runner list it read, it takes each queued, scheduled or running Batch job of that installation whose name matches no runner in those lists. Such a VM had its runner removed and its Batch delete fail. It can also be a VM whose runner finished its job and left GitHub's list, which the `completed` delivery deletes as well. The pass then reads each of the installation's repositories for that one name, with the `name` query parameter of [List self-hosted runners for a repository](https://docs.github.com/en/rest/actions/self-hosted-runners#list-self-hosted-runners-for-a-repository), and deletes the Batch job only when every read succeeded and none lists the name. A failed read keeps the VM and fails the pass. The read by name is there because a runner that leaves GitHub's list between two page reads moves the runners after it onto a page already read, so the full list can miss a busy runner. `launch` registers the runner before it creates the Batch job, whose request carries that runner's configuration. The pass reads Batch before GitHub, so a VM created after the Batch list returns is not in it. A delivery can still create a VM while Batch is listing, so the pass also skips a VM whose Batch create time is at or after the time the pass began, and a later pass judges it. A VM created before the pass began whose runner no read lists yet is deleted; its job still waits, so a later pass relaunches it once it has waited `RELAUNCH_AFTER`.
- The pass sweeps an installation's VMs before it relaunches or retires that installation's jobs. Its Batch list still shows a VM those steps delete as running, so a sweep after them would delete that VM again, or a VM a late delivery had since created under its name.
- The leftover-VM step leaves alone a VM with no `ge-installation` label (started before 2026-11-24), one of a suspended installation, and one of an installation whose repository or runner list GitHub refused; each ends at `MAX_RUN_SECONDS`. When Batch refuses the pass's list, the leftover-VM step deletes no VM. It gets one case wrong. A repository removed from a still-installed installation while its review runs is no longer read, so that review's VM is deleted mid-job.

An installation, repository or run GitHub will not list, a refused Batch or runner list, a runner whose job status GitHub will not report (a 404 on that read is skipped, not reported, as the route table says), or one job that fails stops none of the others: the pass raises once at the end, and its `housekeeping` log line reads `result=error:RuntimeError`, with the installations, repositories, runs and runners named in the error. A late delivery that takes the runner name or the Batch id back between the pass clearing it and launching is not a failure: the pass starts nothing, and the next pass relaunches the job only if it still waits. A delivery that arrives while a pass launches the same job registers against a held name and starts nothing, so the job gets one runner.

## The runner image

`images/review-runner/Dockerfile` builds on Ubuntu 24.04 by digest, the release `ubuntu-latest` is. It holds the Actions runner 2.338.2 (SHA256 from its release notes), Node from `.nvmrc` through the web image's installer, and git, Python, jq, make, curl, tar, unzip, xz and zstd. The `runner` user has uid 1001, has no sudo and owns `/opt/node`, so `npm install -g` works without it. A step that needs root fails here, unlike on a hosted runner, so no runner row's `install` calls `sudo`: the Antigravity row copies `agy` into npm's global bin directory, `/opt/node/bin` here, where `npm install -g` puts the other CLIs. The actions the workflows call install the rest themselves.

The image is built by hand for `linux/amd64` and named by digest in `GE_API_REVIEW_RUNNERS_IMAGE`; no release rebuilds it. The entrypoint unsets `RUNNER_JIT_CONFIG` before it starts the runner, so job steps do not inherit it.

## The VM and its account

The Batch job is the trial lane's shape with three differences, set in `RunnerShape.request` through two fields on `BatchJobRequest`:

- **Bridged network.** The trial runner uses the host network to keep the VM's token. The review container is bridged, so the VM's `DOCKER-USER` rule drops its TCP to the metadata address and it cannot get the VM's token.
- **No host path.** The Docker socket and `/work` are not bound, so the container cannot start other containers or read the host.
- **Four security options.** `seccomp`, `apparmor` and `systempaths` are unconfined because Codex's sandbox creates user namespaces and mounts `/proc` in them, which Docker's defaults refuse. They add no capability: the `runner` user's effective set is empty. Unmasked, `/proc/sys` is writable by root in the container, and `kernel.core_pattern` there runs a program as root on the VM. So the image has no sudo and `no-new-privileges` stops a setuid binary from raising the user, which leaves the job no way to become root. `open-code-review.yml` calls `sudo -n sysctl` only when `kernel.apparmor_restrict_unprivileged_userns` reads 1, so it needs no root while the VM's host has it at 0 or absent.

The job and its VM carry the label `ge-purpose=review-runner`, since 2026-11-24 also `ge-installation=<installation id>` for the relaunch step ([A lost delivery](#a-lost-delivery)), and neither `ge-user` (#1796) nor `ge-organization` (STA-65): a review job names a repository and an installation, never a platform user or billing organization, so Google billing shows runner spend as a platform cost ([compute-usage-metering](compute-usage-metering.md)).

The VM is `STANDARD`, never Spot, has a 65-minute limit (the workflows stop at 60) and no retry. It runs as `ge-review-runner` (`infra/control-plane/dev/review_runners.tf`), which reports to Batch, writes logs and reads the `ge` image repository. `test_review_runner_access.py` fails if any other Terraform file names that account. The Batch worker account submits the job and may act as the runner account.

## Settings

All five are in `ge-main-control-plane-env` (`infra/main-vm/env.example`): `GE_API_REVIEW_RUNNERS_APP_ID`, `_PRIVATE_KEY`, `_WEBHOOK_SECRET`, `_IMAGE` and `_SERVICE_ACCOUNT`. `GE_API_REVIEW_RUNNERS_MACHINE_TYPE` defaults to `e2-medium`. The project, region, network, boot image and disk size are the Batch lane's (`GE_GCPBATCH__*`).

## Turning it on

Each step changes production and needs the principal's yes. Steps 1 to 5 were done by 2026-11-16; the first run's deliveries came through the App's install.

1. Apply `infra/control-plane/dev` and read `terraform output review_runner_service_account` (done 2026-11-16).
2. Build and push the image from a clean checkout, and note its digest (done 2026-11-16):
   ```
   docker buildx build --platform linux/amd64 -f images/review-runner/Dockerfile \
     --build-arg GE_SOURCE_COMMIT="$(git rev-parse HEAD)" \
     -t us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/review-runner:"$(git rev-parse --short HEAD)" --push .
   ```
3. Add the five settings as a new version of `ge-main-control-plane-env` and rewrite the VM's env file ([main VM](../runbooks/main-vm.md)) (done 2026-11-16).
4. Set the App's webhook URL to `https://app.standardenvs.com/api/github/review-runners` (done 2026-11-16 at `dev.standardenvs.com`, which the App still names until the 2026-12-11 cutover repoints it).
5. Install the App on this repository alone (done by 2026-11-16).

## Turning it off

Revert the `runs-on` line of the `review` job in `code-review.yml` and `open-code-review.yml` to `ubuntu-latest`. A pull request runs its own copy of a workflow, so the revert's own reviews run where its files say: on GitHub's machines. Until that PR merges, other open pull requests still ask for the runners. The settings, the App and the image can stay; with no workflow asking for the labels, the route starts nothing.

## First run on GitHub (2026-11-16)

The tests use stand-ins for GitHub and Batch. The first real run was the two review workflows on pull request 2026: run 43878389992 (Code review) and run 43878390026 (Open Code Review).

What it showed:

- `generate-jitconfig` worked with `administration: write`. Both `queued` deliveries answered 202 at 13:42:45 UTC, and each job ran on the runner named for it (`review-runner-133337396457`, `review-runner-133337396301`).
- Each job's labels were `self-hosted,review,review-<run id>-1`, and each job ran on its own runner.
- A Batch VM took 2 min 20 s and 2 min 36 s to start the jobs: queued at 13:42:39, started at 13:44:59 and 13:45:15.
- `kernel.apparmor_restrict_unprivileged_userns` is not 1 on the VM's host: the sandbox step read it and passed in 27 ms without calling sudo. The image built without sudo ran the runner.
- Code review ran its full review in Codex (`codex`, `gpt-6-luna`, effort `xhigh`, `sign_in`, seven reviewers, `status: complete`) and posted 2 findings, in 9 min 2 s. Open Code Review read its card, which was Off, skipped its review steps and ended green in 21 s.
- After each job ended, its runner was gone from GitHub's list and its Batch job was deleted (`DELETION_IN_PROGRESS` within 15 s of the job's end).
- Deliveries for other workflows' jobs, which carry no `review` label, were answered 200 and started nothing.

Still unproven:

- that a just-in-time runner carries only the labels it was given: the runner's own label list was not read before it was removed;
- that GitHub answers 422 when asked to delete a runner that is running a job: no run exercised it;
- that `generate-jitconfig`'s 409 means the runner name is already taken: the reference lists the code but not its cause, and not observed on a real run;
- that `GET /repos/{owner}/{repo}/actions/runners?name=` returns only the named runner, which `remove_unused` relies on instead of paging, and lists that runner, which the relaunch pass's read by name relies on: the reference documents `name` as a query parameter (read 2026-11-24), but neither was read on a real run;
- that GitHub's runner list shows a just-in-time runner as soon as `generate-jitconfig` answers, which the relaunch pass's leftover-VM step relies on: not read on a real run. A runner GitHub has not listed yet is missing from the read by its name too; that read, made a moment after the full list, only gives it that much longer to appear;
- whether Codex's sandbox ran inside the container or fell back: the review completed either way, and the session's sandbox mode was not read;
- Open Code Review's review steps on these machines: its card was Off.
