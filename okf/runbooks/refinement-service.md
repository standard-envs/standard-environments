---
type: runbook
title: "Connect the app to the refinement service"
description: "The app's seven settings for the refinement service, how to make, install and replace the key it signs with, and what to read when a page says refinement is unavailable."
tags: [runbook, workflows, secrets, authorization]
timestamp: "2026-12-25"
status: draft
sources:
  - resource: "services/api/src/ge_api/services/refinement_claim.py"
  - resource: "services/api/src/ge_api/services/refinement_service.py"
  - resource: "services/api/src/ge_api/routers/refinement.py"
  - resource: "services/api/src/ge_api/settings.py"
  - resource: "services/api/src/ge_api/main.py"
  - resource: "services/api/src/ge_api/deps.py"
  - resource: "services/worker/src/ge_worker/run_end_events.py"
  - resource: "services/worker/src/ge_worker/data_removals.py"
  - resource: "infra/main-vm/compose.yaml"
  - resource: "infra/main-vm/env.example"
  - resource: ".env.local.example"
  - resource: "services/api/src/ge_api/services/google_callers.py"
  - resource: "services/api/src/ge_api/routers/internal_refinement.py"
  - resource: "infra/refinement/main.tf"
  - resource: "infra/refinement/outputs.tf"
  - resource: "infra/refinement/variables.tf"
  - resource: "infra/refinement/job_events.tf"
  - resource: "services/api/src/ge_api/services/api_proxy.py"
  - resource: "services/worker/src/ge_worker/batch_events.py"
  - resource: "services/worker/src/ge_worker/refinement_ends.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0093-workflow-run-ended-event.md"
  - "okf/adrs/adr-0096-deleted-data-is-removed-on-a-date.md"
  - "okf/adrs/adr-0099-refinement-sessions-kept-for-the-admins.md"
  - "okf/adrs/adr-0108-workflow-lane-deletion.md"
  - "okf/adrs/adr-0136-direct-state-pack-uploads.md"
  - "okf/architectures/trace-data.md"
  - "okf/runbooks/main-vm.md"
depends_on: []
---

# Connect the app to the refinement service

The app calls one private service ([ADR-0086](../adrs/adr-0086-refinement-service.md)).
Each read carries a claim the app signs: who is looking, at whose workflows, and whether
they may act. A caller can only narrow that to read-only for the owner
([ADR-0133](../adrs/adr-0133-hosted-edd-whiteboard.md)); it cannot grant action to anyone
else. The service holds only the public half of the app's key. The control worker
also [tells the service when a run has ended](#when-a-run-ended-event-doesnt-arrive), as
another Google account and with no claim.

These steps have not been run against a deployed service yet. The commands that make the
key were run on 2026-12-22.

## The settings

| Setting | What it holds | While it is empty |
| -- | -- | -- |
| `GE_API_REFINEMENT_SERVICE_URL` | the service's address | the app hides refinement runs/rounds, `On`, `Refine`, `Start a refinement`, `Event log`, `Master & rounds` and `Custom models`, and service-dependent routes answer 404; `/refinement/workflows/{id}/database` remains available, and workflow owners can also stage [Loop settings](../adrs/adr-0110-staged-loop-settings.md), lane `Grouping`, Target and credentials across workflow, lane and standalone `/settings` pages (`STA-1775`, `STA-1777`), while shared readers remain read-only |
| `GE_API_REFINEMENT_CLAIM_PRIVATE_KEY` | the app's Ed25519 key, a PEM on one line with `\n` escapes | with an address set, calls to the refinement service answer 503; `/refinement/workflows/{id}/database` remains available, and so do repository links and credential choices |
| `GE_API_REFINEMENT_SERVICE_AUDIENCE` | the audience Google's token is made for, which is the service's own address on Cloud Run | no Google token is sent. That is right for a local service only; the app logs a warning when it starts with an `https` address |
| `GE_API_REFINEMENT_SERVICE_ACCOUNT` | the Google account the refinement service runs as, `ge-refinement@general-envs-poc-20260824.iam.gserviceaccount.com` (infra/refinement, the service account); it must differ from the job's, or the API does not start | the app's refinement routes answer 404 to the service and its jobs, so nothing starts |
| `GE_API_REFINEMENT_JOB_ACCOUNT` | the Google account the refinement jobs run as, `ge-refinement-job@general-envs-poc-20260824.iam.gserviceaccount.com` (`deploy.job_account`, infra/refinement) | the same 404, so nothing starts |
| `GE_API_WEB_ORIGIN` | the app's public `https` origin, such as `https://dev.standardenvs.com`. The service and its jobs make Google's token out to it, so the service is given the same text | the same 404, so nothing starts |
| `GE_WORKER_REFINEMENT_EVENTS_SUBSCRIPTION` | the pull subscription with Batch's messages about refinement jobs, `projects/general-envs-poc-20260824/subscriptions/ge-refinement-job-events-prod` (`infra/refinement` makes it and lets the worker's Batch account read it) | no message tells the control worker that a job ended. Its next reconcile (every 300 s by default) books the job's machine time, and ends its access if neither the job nor the service has. The reconcile does this where `GE_WORKER_USAGE_CLOSE_ENABLED` is `true`, as on the main VM |

In production they are rows of `ge-main-control-plane-env`
([main VM, step 2](main-vm.md#2-fill-the-secrets)). The workers read the same file, so
`compose.yaml` sets the private key to nothing for them: only the API signs.

`GE_API_WEB_ORIGIN` has a second use. The address the app gives out for a private CLI proxy,
and for any CLI proxy in a team run, starts with `GE_WORKER_TASK_QA_API_URL`, or with this
origin while that one is empty. Unless the one used starts with `https://`, the app gives no
address and says `Missing HTTPS API origin for the private CLI proxy`.

## Connect it for the first time

The address goes in last, because it is what turns the pages on.
Evals needs a service that has the eval routes (STA-1411). With an older one, Evals under
Evaluations stays blank and an eval's page reads "Eval not found."
An eval's reasons and task files, and Accept, Take and Drop, need a service that has those routes
(STA-1452). Before enabling the STA-1659 browser sender, deploy the app API that
accepts `repository_id` and returns it with the workflow or lane token. Both the
current and previous (rollback) service revisions and their job engines must support
the ID. Let queued decisions from before ID support finish first. Older clients
can still send a name alone and cannot distinguish a same-name replacement.
The map of a map-only eval needs a service with that route (STA-1442). With an older one, the eval's
page reads "Could not load the map."
Build eval on a MAC team's form needs a service that offers `map_workflow` and `build_eval`
(STA-1889) and an app API that forwards `map_only: false` (STA-1896). Deploy the API no later than
the web page: an API from before it drops the false, and the service refuses that start with
`no_team_evals`. With an older service the form only maps.
Retry team build (STA-1895) needs the hosted `GET /v1/evals/{id}/retry-form` and
`POST /v1/evals/{id}/retry` routes (STA-1891). An app form read returning 404 hides
the offer. A 503 shows a read error with Retry. The eval remains readable.
Building an eval from a completed map (`GET /refinement/evals/{eval_id}/build-form` and
`POST /refinement/evals/{eval_id}/build`, STA-1886) needs a service with those routes (STA-1876).
With an older service the build-form check returns 404 and the map stays readable without the action.
The owner's Eval library reads (`GET /refinement/eval-library` and
`GET /refinement/eval-library/{task_id}`, STA-1871) also need a service that has the hosted Eval
library routes (STA-1860). With an older service they fail rather than returning an empty library.
The app forwards the filters with the same owner-only claim as an eval read; malformed cursors
and task IDs answer 404 `Eval not found` before the service is called.

[Saved Eval library artifacts](../adrs/adr-0132-eval-library-artifacts.md) require
the service's `/v1/eval-artifacts` reads. Check the signed owner's list and manifest
first. For a 409 on preview or download, compare the requested revision to a fresh
manifest. A matching revision can still return 409 if the artifact is unavailable.
Saving and deleting also require the corresponding [write routes](../architectures/trace-data.md#routes-and-access)
under `/v1/eval-artifacts`. After an unreadable receipt, check the owner's library
before retrying the same request with its original UUID.

Direct State Pack uploads require the four companion controls under
`/v1/eval-artifacts/state-packs/{pack_id}/uploads` and the
[staging configuration](#state-pack-staging). The app sends the original
control JSON with the acting owner's claim. An unavailable signer gives
`503 unavailable` on open and target. Check the deployed service and signer
settings before retrying. After a lost finalize reply, retry with the same
upload and request IDs. A new commit invalidates the owner's Eval library,
and GE also invalidates it when a finalize outcome is ambiguous. An ordinary
receipt replay does not invalidate the library again.

Make variation (STA-1897) needs the service's `GET /v1/eval-library/{source}/variation`
and `variation_of` support on `POST /v1/evals` (STA-1885). If the seed read fails, the eval
page omits Make variation and the form reports the variation as unavailable.
Resume mapping and Resume map and build (`GET /refinement/evals/{eval_id}/resume-form` and
`POST /refinement/evals/{eval_id}/resume`, STA-1898) need a service with the STA-1894 resume
routes (`47dba5aa` or newer). With an older service, `/resume-form` answers 404 and the Eval
detail page hides the Resume panel; a 503 renders a retryable unavailable alert.

The MAC team editor needs the service release with STA-1881, which supplies
`POST /v1/rounds/{round_id}/team-check` and accepts typed overrides on
`POST /v1/evals`. With an older service the editor cannot load its linked
plugins, and the untouched saved-team form can still map its workflow.

1. Check that the VM's runtime account may call the service (`roles/run.invoker`).
2. Make the key pair in shell variables, so the private key never becomes a file. This
   needs OpenSSL 3; macOS's own `/usr/bin/openssl` can't make this kind of key.

   ```bash
   key="$(openssl genpkey -algorithm ed25519)"
   printf '%s\n' "$key" | openssl pkey -pubout -outform DER | tail -c 32 | base64
   ```

3. The line it prints is the public key. Give it to the service, which must be running
   with it before the app signs with the other half.
4. Add the private key to the app's secret (bash; `P=general-envs-poc-20260824`). It
   prints the names that changed, never a value. If the current settings can't be read, or
   are empty, it stores nothing and keeps `key`, so the step can be run again.

   ```bash
   name=GE_API_REFINEMENT_CLAIM_PRIVATE_KEY
   if old="$(gcloud secrets versions access latest --secret=ge-main-control-plane-env --project=$P)" && [ -n "$old" ]; then
     new="$(printf '%s\n' "$old" | grep -v "^$name="
            printf '%s=%s\n' "$name" "$(printf '%s\n' "$key" | awk 'NR>1{printf "\\n"} {printf "%s", $0}')")"
     diff <(printf '%s\n' "$old" | cut -d= -f1 | sort) <(printf '%s\n' "$new" | cut -d= -f1 | sort)
     printf '%s\n' "$new" | gcloud secrets versions add ge-main-control-plane-env --project=$P --data-file=- &&
       unset key old new
   else
     echo "The current settings could not be read, or are empty. Nothing was stored."
   fi
   ```

5. Only once the risk TM-40 is accepted ([the threat model](../architectures/security-threat-model.md)): the principal decides that. Add the two accounts, the audience, `GE_API_WEB_ORIGIN` and
   `GE_WORKER_REFINEMENT_EVENTS_SUBSCRIPTION` ([what each holds](#the-settings)) the same way as
   step 4. Before each one, set `name` and `key` again: step 4 unsets `key`, and an empty `key`
   stores an empty value. A one-line value goes in as it is. Add the address last, the same way,
   then
   [rerun the boot script](main-vm.md#3-rerun-the-boot-script).

### The day the address is set

The app keeps each [run-ended event](../adrs/adr-0093-workflow-run-ended-event.md) from the
day it can take them, also while no address is set. When the control worker starts with an
address, it sends **every event kept until then, oldest first** for each owner. A workflow whose
refinement is off at the service starts no round for them. To see how many will go out:

```sql
SELECT count(*), min(at) FROM workflow_run_events
JOIN trace_folders ON folder_id = workflow_id AND owner_id IS NOT NULL
WHERE delivered_at IS NULL AND refused_at IS NULL;
```

The events of a deleted workflow are kept with it and never sent.

Loop settings that owners staged before that day are not sent by a worker. The API hands over a
workflow's when its owner's page asks for it, or when its owner saves a setting or presses a button
that starts work ([ADR-0110](../adrs/adr-0110-staged-loop-settings.md)). To see what is still waiting:

```sql
SELECT workflow_id, lane, name, saved_at, reason, claim_until FROM workflow_staged_settings
ORDER BY workflow_id, lane, name;
```

A row that stays after its owner has done so is one the service refused, or one that waits for a
refused CLI or model. `reason` has the service's sentence, which the owner's settings read gives in
`staged_left`. Until the owner saves or clears it, that workflow's presses that start work, saves
aside, answer 422. A row with no reason can also be one the service gave no answer to, or one after
it. The owner's next press sends those again. While `claim_until` is ahead a handoff has the row, and
saves and presses that start work answer 409. A handoff whose process died leaves that for up to 10
minutes.

The control worker reads the address and the audience from the same file as the API. It
calls as the Batch worker's account (`GE_GCPBATCH__WORKER_SERVICE_ACCOUNT`), which needs
`roles/run.invoker` on the service.

**A local service.** A local worker sends it events only from a database of its own, made by
`mise run dev:db`. On the shared one it sends none, whatever address it has, and logs nothing
about it: the events would be marked delivered, and the real service would not get them.

## State Pack staging

Before merging the first [direct upload](../adrs/adr-0136-direct-state-pack-uploads.md)
configuration, confirm that `state-pack-uploads/` is unused in
`<project>-refinement`. Show the owner the actual Terraform plan lines for
that bucket. Check for one `Delete` rule with `age = 1` and
`matches_prefix = ["state-pack-uploads/"]`. [Deploy](main-vm.md#after-a-merge-that-changes-the-vms-config)
applies this root on release.

After rollout, supply the service with `deploy.pack_upload_signer` and
`deploy.bucket` from the same Terraform output. Before enabling browser
uploads, check a [Cloud Storage XML preflight](https://docs.cloud.google.com/storage/docs/cross-origin)
from each configured `hub_origins` entry. Request `PUT` with `Content-Type`,
`x-goog-content-length-range` and `x-goog-if-generation-match`. Verify that
`Access-Control-Allow-Origin` matches the requesting origin, that the allowed
methods and headers include the request, and that the response omits
`Access-Control-Allow-Credentials`. An unlisted origin should receive no
allow-origin header, even on HTTP 200.

## Replace the key

The service accepts two public keys at a time, and works out which one signed a claim from
the key itself. No call is refused if the steps run in this order:

1. Make a new pair (step 2 above) and give the service the new public key beside the old one.
2. Put the new private key in the app's secret (step 4 above) and rerun the boot script.
3. Wait 6 minutes. A claim is good for 5, and the service allows 1 more for a fast clock.
4. Take the old public key away from the service.

If the private key may have been read by someone, take the old public key away first. Every
route that calls the service then answers 503 until step 2 is done.

## When a page says "Refinement is unavailable"

The API logs one line for each call that failed, a button's press included, with the
owner's id and the reason. It never logs the address, a claim or the service's own text.

| The line ends with | What to look at |
| -- | -- |
| `GE_API_REFINEMENT_CLAIM_PRIVATE_KEY is not set`, or `is not an Ed25519 PEM key` | the row in the secret: one line, `\n` escapes, the right kind of key |
| `Google's token: ...` | the audience, and whether the machine has a Google account to ask with |
| `status 401 claim_refused` | the service doesn't have this key's public half |
| `status 401 claim_expired` | the VM's clock or the service's |
| `status 401` or `status 403` alone | Google refused the call: the invoker role or the audience |
| `status 404` | the service and the app disagree on a path or the record format |
| `the call: TimeoutError` | the service took over 10 seconds. A press that can start work is not cut off there |
| `the call: ...`, or any other status | the service is down or can't be reached |

## When a run-ended event doesn't arrive

`workflow_run_events` has one row for each event. `attempts` says how often it was sent,
`next_attempt_at` when it goes again, and `last_error` why not yet:

| `last_error` | What to look at |
| -- | -- |
| `no_answer` | the service is down, took over 300 seconds, or Google gave no token. The worker's log names the kind of failure |
| `try_later` | the service answered 503; nothing to do |
| `not_allowed` | the invoker role, the audience, or which account the service takes events from |
| `not_found` | the address, or a service too old to know `/events/runs` |
| `error` | any other status; the service's log |
| `facts_changed`, `not_understood` | the service refused the event for good (`refused_at`). It is not sent again |

An owner's events wait for each other: the oldest goes first. A new event of that owner sends
the oldest at once, whatever its time says.

**After a wrong setting is put right,** the events still wait for their time, which can be as
long again as the setting was wrong. To send them now:

```sql
UPDATE workflow_run_events SET next_attempt_at = NULL
WHERE delivered_at IS NULL AND refused_at IS NULL;
SELECT pg_notify('ge_worker_queues', 'queue:run-end-events');
```

## When a removal doesn't go through

`data_removals` has one row for each deleted lane, deleted workflow, and closed account
([ADR-0096](../adrs/adr-0096-deleted-data-is-removed-on-a-date.md),
[ADR-0108](../adrs/adr-0108-workflow-lane-deletion.md)). It follows the service's
part. The app's own part doesn't wait for it: a deleted lane's app rows go in its request,
and on a workflow's date the reconcile's `kept_workflows` step deletes its traces. This lists
what is late:

```sql
SELECT removal_id, scope, owner_id, workflow_id, lane, remove_at, stopped_at, attempts, next_attempt_at, last_error
FROM data_removals
WHERE removed_at IS NULL AND (remove_at < now() OR attempts > 0)
ORDER BY remove_at;
```

`stopped_at` is empty until the service has said that no job is left, and the removal waits
for that and an hour more. A row long past its time with no `last_error` is one no worker asks
for. A local worker never asks for production's, so look whether production's own worker runs
and has the address. `attempts` counts the calls in a row that failed. `last_error` has
the words of the table above, except that `not_understood` is asked again too, and two more:

| `last_error` | What to look at |
| -- | -- |
| `stopping` | a job is still being deleted. If it stays so, the service's log |
| `not_stopped` | a job was open on the date. The worker stops it first; nothing to do |

After a wrong setting is put right, send them now:

```sql
UPDATE data_removals SET next_attempt_at = NULL WHERE removed_at IS NULL;
SELECT pg_notify('ge_worker_queues', 'queue:data-removals');
```

The migration `d7b2f04c9e61` is not undone while a deleted workflow is kept: without
`former_owner_id` its row would have no owner, so the downgrade refuses. Fix forward, and
never delete kept workflows to get past it. `e2a64c0b97f3` is not undone either once
collecting was turned on ([ADR-0099](../adrs/adr-0099-refinement-sessions-kept-for-the-admins.md)),
because the collected sessions have no owner to go back to. `f4c82d1a9b37` refuses
downgrade while any open `scope = 'lane'` removal (`removed_at IS NULL`) remains so
pending service cleanup is not dropped.
