# Hidden grading criteria of the analyzed tasks

Never shown to the agent under test. Grouped by the run file that holds them.
Each grader's own words: its criteria where the file keeps them, otherwise its rationale or
its checks. They show what the grader applied, never whether it was right.

## files/01966410-6937-43d5-8e6b-d0840660b2d5/sha256-f7e2f8c6003873ca8883cc1cd__6vB3U6D/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/0894accf-9372-4825-9d8f-7ad4b7cd15e1/sha256-f9b409e08ab454d767304c9b0__iHK6EY4/steps/validator/verifier/reward-details.json

- Verify clean Studio settings before launching

When Studio is changed directly after a prior successful load—for example, the same model is reloaded with a smaller context or fewer lanes—the endpoint props can still match the saved request, so `dirty` is false and this returns without contacting Studio. `modelSettings.save()` then resolves and the launcher creates the run; only the worker's post-submission live refresh discovers the drift and fails the newly created job. The launch path needs a live verification even when the form has no edits so a mismatch prevents submission as intended.
- Honor durable leases despite stale local jobs

In a worker process whose `load_jobs` map still contains a terminal `loaded` or `failed` job for this endpoint, a manual load started by the separate API process sets `studio_load_expires_at` but this condition ignores it merely because the key exists locally. Since the later `in_flight.state == "loading"` check also ignores that terminal job, the worker can admit a new run against the old loaded facts while the API is changing the model or its settings. Only an actively loading local job can plausibly supersede the durable lease; terminal registry entries must not bypass it.

Also reported as: Worker ignores API settings reservation once it has any past load job

The new reservation check skips the hold whenever `endpoint_id in load_jobs`. That map also keeps finished jobs: after a successful auto-load the job stays in the map with state "loaded". `_studio_load_outcome` only pops it on failure or when the alias is found unloaded again, and once the candidate row reads loaded it is never called. So after one auto-load on an endpoint, that worker stops honouring an API Save-settings reservation on it. The next check only blocks while its own job is `loading`, so the worker goes on admitting trials onto the model the API is about to drain and reload. That defeats the drain-before-reload guarantee, and those trials run against a changing context or lanes setting. Fix: exempt the endpoint only while this worker's own load is actually in flight.
- Preserve context facts when live status omits them

When `/v1/status` identifies the active model but omits either optional context field, these assignments overwrite previously probed non-null facts with `None`. A route with a frozen context is then rejected as drifted from its saved value to `None`, and if both values are erased a later automatic load without saved preferences can fall back to 4096 instead of the known model context. Preserve the stored values when the live response is unknown, as `refresh_endpoint` already does for these fields.
- Register Studio settings for self-hosted judges

The new pre-submit save registry is connected only to `AgentSelector`, whose settings forms are rendered for target cards, while the adjacent `JudgeControls` has no corresponding registration. A Studio model selected solely as the self-hosted judge is nevertheless a load-bearing route—the existing `studioLoadNotices` explicitly includes `judgeAlias`—so its saved settings are not applied or verified until worker admission after the run has already been created. Include the selected Studio judge in the same pre-submit settings workflow as entry models. CLAUDE.mdL14-L14
- Security: Avoid waiting on endpoints under the global admission lock

An authenticated endpoint owner can stall admissions for every tenant by starting a slow `refresh` on their Studio endpoint and then calling `load`. These new lines take the database-wide worker admission lock before `_lock()` waits for that endpoint, while `refresh_endpoint()` holds the endpoint lock across probing the owner-controlled server. Workers use the same key for count-and-claim, so repeated paired requests keep queued jobs from starting. Authentication and the probe timeout only constrain who can trigger this and each hold's duration. Do endpoint/network work before the global lock, or use a nonblocking endpoint lock and keep the global critical section DB-only.

Also reported as: One global advisory lock serializes every load across all endpoints and users.

The `pg_advisory_xact_lock` key is constant (`0x474521`). The request transaction holds the lock until commit. `begin_load` also awaits `_target` while it holds the lock. `_target` makes an external network probe. A slow or unreachable Studio endpoint therefore blocks loads for every other user, and blocks worker auto-loads, until that probe times out. Derive the lock key from `endpoint_id` so that only loads on the same endpoint wait for each other. The row lock from `_lock` already serializes the same endpoint, so check whether the global lock is needed at all.

✅ Confirmed as addressed by @davidbzyk

## files/091a1dd3-9802-4257-a3e4-3d5b2784d029/sha256-4d67afff7c5cbad0512b436db__iKuDxZg/steps/validator/verifier/reward-details.json

- Keep completed rounds reachable beyond the page cap

When a benchmark has more than `settings.max_page_size` completed rounds (500 by default), the API clamps this request while still reporting the larger `page.total`; with the offset fixed at zero and the completed-round navigation removed, every row after the first 500 becomes unreachable. Preserve pagination controls or explicitly fetch all pages before rendering the combined table.
- Restore a unique key for leaderboard rows

When two contributors complete the same round for the same configuration, both rows have this identical key because the service groups rows by configuration, submitter, and round number but omits the submitter from the response. React can therefore reuse or reconcile the wrong `<tr>` when scores reorder or the query refreshes; retain an index component as before or expose a stable unique row identifier.

Also reported as: Use a submitter-scoped identifier in the row key.

The leaderboard groups completed rounds by `config_digest`, `round_submitter`, and `round_number`. Different submitters can therefore produce rows with the same `configuration.digest` and `roundNumber`. The API omits `round_submitter`, so the page creates duplicate React keys.

Expose a stable, non-sensitive row identifier that incorporates `round_submitter`, or include an equivalent discriminator in the key. The collision can affect React reconciliation, but the evidence supports a localized rendering issue, not a major data-integrity or workflow failure.
- Recover when the incomplete-round offset becomes stale

When the user is viewing the last incomplete round and that round becomes complete before the focus-triggered refetch, the saved offset can move past the new total; the API then returns `nearestIncompleteRound: null` even if earlier incomplete rounds remain. This conditional hides both the round and its navigation, leaving those remaining rounds inaccessible until the leaderboard is unmounted, so reset or clamp the offset when the requested page is empty.

Also reported as: Recover an invalid incomplete-round offset.

If the selected last incomplete round completes, a stale-query refetch can return a smaller total and no selected round. The component then hides both navigation buttons while retaining the invalid `incompleteOffset`. Clamp the offset to the new total, or reset it to `0` when no incomplete rounds remain.

✅ Confirmed as addressed by @davidbzyk

## files/0bb640d8-429c-4e0a-8981-d7a4dfa88d5c/sha256-1d335509e57285868a63f391a__75SqCYD/steps/validator/verifier/reward-details.json

- KeyError will be raised if hosted metadata exists but lacks the 'contract' key

The `hosted_metadata()` function validates the JSON is a dict but doesn't check for required keys.

```python
metadata = hosted_metadata()
if metadata and "contract" in metadata:
    return metadata["contract"]
return runner_contract_digest()
```

Without this fix, a malformed `runner-contract.json` file will crash the worker on startup.
- Security: Authenticate runner publications before adoption

When an attacker can push to the configured runner repository and the AWS worker needs a new toolchain contract, this branch replaces the deployment's digest-pinned runner with the predictable `toolchain-*` publication solely because attacker-controlled OCI labels and Entrypoint match. `compatible_publication()` checks no signature, attestation, or trusted build receipt, and the build activity also returns an existing tag without building the requested commit. The adopted digest is then run with each phase role and a writable Docker socket, exposing agent/judge secrets and result integrity. Require builder-authenticated provenance bound to the digest before adoption.
- Re-run preparation for already queued VM jobs

When a VM job was already waiting with `wait_reason == "capacity"` before a toolchain deployment, its workflow remains in `ADMIT`, but this condition prevents `mark_waiting()` from changing it to `runner_image`. The dispatcher can therefore admit it without starting preparation; if no compatible publication exists yet, the newly deployed worker rejects the stale image at launch instead of automatically building it. Pending VM rows already carrying an admissible wait reason need to pass through the new preparation gate too.
- Preserve the grader phase during runner preparation

When the toolchain changes after the agent VM finishes, the grader transition sets `runner_pending`, but this early hold result causes `run_group_phase_stage()` to return `("agent", PREPARING_RUNNER)` before it parses the existing handle. Such runs are therefore reported in the wrong phase while waiting for the grader image; the runner hold should retain the phase from the handle for already-running jobs.
- Ignore disabled AWS regions when selecting the repository

AWS readiness and execution intentionally use only enabled regions, and `AwsBatchSettings.missing()` likewise does not validate disabled regions, but this property inspects every entry saved in `_original_images`. A retained disabled region with an empty or different runner repository therefore makes preparation fail with “must share” even when every enabled region is consistently configured. Derive the repository from `self.regions` or otherwise filter the original map to enabled regions.
- Terminalize permanent phase-preparation errors

At an agent-to-grader boundary, `_prepare_runner_image()` can raise an ordinary `ValueError` for permanent faults such as unavailable source metadata, an invalid repository, or an unrelated configuration refusal. This block handles only `RunnerPreparationFailed`, so those errors fall into the generic status-check handler below and leave the job `RUNNING`; every later poll repeats the same deterministic error indefinitely instead of cancelling and terminalizing the job as `runner_image_preparation_failed`.
- Probe the current image instead of cached readiness

The preparation gate uses the runners' readiness-cached contract methods, whose results remain valid in memory for 60 seconds. For the mutable GCP runner tag, if the tag is deleted or repointed after a cached green result, a newly submitted job clears its `runner_image` hold here without observing the mismatch; the launch then discovers the stale image and is nacked as a runner transport failure, consuming an attempt rather than starting preparation. Use an uncached launch probe for this correctness gate, leaving the cache only for readiness endpoints.
- Adopt intended GCP jobs before preparing another image

In the crash window after `_create()` persists `advance_pending` and the provider accepts the Batch job but before `_adopt()` records `job_name`, the next status poll must run `_adopt_intended()` to recover that live job. This new guard runs first, so a toolchain change can hold observation for the entire build; worse, if preparation fails permanently, the worker invokes `cancel()`, which sees no `job_name`, terminalizes the handle, and can leave the already-created Batch job running untracked. Recover an intended external job before applying the guard that only governs genuinely new creates.
- Require a manifest-specific 404 before rebuilding

This classifies any `404` anywhere in Buildx's stderr as a missing image, although the command can also report 404s from authentication/token endpoints or other registry requests. In those cases `_inspect()` violates its stated outage behavior and starts an expensive build instead of retrying the registry fault, potentially exhausting the preparation retry/deadline budget. Only diagnostics that identify the requested manifest or exact reference as absent should return `None`.

## files/0db6f9f6-7dcf-4df4-a4f2-8da290878111/sha256-f9b409e08ab454d767304c9b0__UbAhjsX/steps/validator/verifier/reward-details.json

- Verify clean Studio settings before launching

When Studio is changed directly after a prior successful load—for example, the same model is reloaded with a smaller context or fewer lanes—the endpoint props can still match the saved request, so `dirty` is false and this returns without contacting Studio. `modelSettings.save()` then resolves and the launcher creates the run; only the worker's post-submission live refresh discovers the drift and fails the newly created job. The launch path needs a live verification even when the form has no edits so a mismatch prevents submission as intended.
- Honor durable leases despite stale local jobs

In a worker process whose `load_jobs` map still contains a terminal `loaded` or `failed` job for this endpoint, a manual load started by the separate API process sets `studio_load_expires_at` but this condition ignores it merely because the key exists locally. Since the later `in_flight.state == "loading"` check also ignores that terminal job, the worker can admit a new run against the old loaded facts while the API is changing the model or its settings. Only an actively loading local job can plausibly supersede the durable lease; terminal registry entries must not bypass it.

Also reported as: Worker ignores API settings reservation once it has any past load job

The new reservation check skips the hold whenever `endpoint_id in load_jobs`. That map also keeps finished jobs: after a successful auto-load the job stays in the map with state "loaded". `_studio_load_outcome` only pops it on failure or when the alias is found unloaded again, and once the candidate row reads loaded it is never called. So after one auto-load on an endpoint, that worker stops honouring an API Save-settings reservation on it. The next check only blocks while its own job is `loading`, so the worker goes on admitting trials onto the model the API is about to drain and reload. That defeats the drain-before-reload guarantee, and those trials run against a changing context or lanes setting. Fix: exempt the endpoint only while this worker's own load is actually in flight.
- Preserve context facts when live status omits them

When `/v1/status` identifies the active model but omits either optional context field, these assignments overwrite previously probed non-null facts with `None`. A route with a frozen context is then rejected as drifted from its saved value to `None`, and if both values are erased a later automatic load without saved preferences can fall back to 4096 instead of the known model context. Preserve the stored values when the live response is unknown, as `refresh_endpoint` already does for these fields.
- Register Studio settings for self-hosted judges

The new pre-submit save registry is connected only to `AgentSelector`, whose settings forms are rendered for target cards, while the adjacent `JudgeControls` has no corresponding registration. A Studio model selected solely as the self-hosted judge is nevertheless a load-bearing route—the existing `studioLoadNotices` explicitly includes `judgeAlias`—so its saved settings are not applied or verified until worker admission after the run has already been created. Include the selected Studio judge in the same pre-submit settings workflow as entry models. CLAUDE.mdL14-L14
- Security: Avoid waiting on endpoints under the global admission lock

An authenticated endpoint owner can stall admissions for every tenant by starting a slow `refresh` on their Studio endpoint and then calling `load`. These new lines take the database-wide worker admission lock before `_lock()` waits for that endpoint, while `refresh_endpoint()` holds the endpoint lock across probing the owner-controlled server. Workers use the same key for count-and-claim, so repeated paired requests keep queued jobs from starting. Authentication and the probe timeout only constrain who can trigger this and each hold's duration. Do endpoint/network work before the global lock, or use a nonblocking endpoint lock and keep the global critical section DB-only.

Also reported as: One global advisory lock serializes every load across all endpoints and users.

The `pg_advisory_xact_lock` key is constant (`0x474521`). The request transaction holds the lock until commit. `begin_load` also awaits `_target` while it holds the lock. `_target` makes an external network probe. A slow or unreachable Studio endpoint therefore blocks loads for every other user, and blocks worker auto-loads, until that probe times out. Derive the lock key from `endpoint_id` so that only loads on the same endpoint wait for each other. The row lock from `_lock` already serializes the same endpoint, so check whether the global lock is needed at all.

✅ Confirmed as addressed by @davidbzyk

## files/0dc1ffd9-2a5f-44b2-89a1-576cf693c55a/sha256-f7e2f8c6003873ca8883cc1cd__HTgaTLA/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/12a100f0-5b1f-485a-93ec-0151b394d4ed/sha256-96181802772ed797abe97fabd__rZzjYrB/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/1d6b8a55-0c8e-4cd6-89fe-7308b2760497/sha256-8a3b70c7a1df714845155f1c2__ZQiRzX3/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/23da121a-9ab9-4041-801c-b02bcec0e979/sha256-c0f05127ba1a859a6202ff262__QUsgzUP/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/25a1554e-db30-4186-93d9-b5d2ae8b23e6/sha256-5e809eb1fa662b85e5634f441__aLQnvHf/steps/validator/verifier/reward-details.json

- Worker signing key exposed

The new grant lets the VM's runtime service account read the admission private key. The API and identity-sync containers use host networking and are not covered by the web-only metadata restriction, so a compromised API container can obtain that account's token and read the worker-only key directly from Secret Manager. It could then mint build admissions despite not mounting the key file. How this was verified: The API can reach the VM metadata token, and that token's service account is granted access to the admission private-key secret.

Also reported as: Keep the admission private key out of the shared VM identity

This grant is to the VM-wide runtime service account, not specifically to the worker container. The API and identity-sync containers also run under that VM with host networking and can reach the metadata token endpoint—the nftables rule blocks only the web container's UID—so an API compromise can mint a runtime token and read `ge-main-runner-admission-private` directly from Secret Manager despite not mounting the file. That key permits forging build admissions accepted by the trusted signer; isolate the evaluator behind a distinct workload identity or provision the key without leaving its secret readable by the shared runtime account.
- Disabling VM removes signer secrets

If `main_vm_enabled` is turned off, Terraform removes all four new secret containers, including the two reserved for the independent signer. Their PEM versions were uploaded outside Terraform state, so turning the VM back on cannot restore those versions; the signer requires a manual recovery upload.

Also reported as: Preserve runner authority secrets when disabling the VM

Setting the documented `main_vm_enabled` switch to `false` makes this `for_each` empty, so the next apply deletes all four Secret Manager containers and every uploaded key version, including the signer-only publication private key and admission public key. Secret deletion is irreversible and includes all versions, so an ordinary VM teardown can destroy the stable authority needed to verify existing publications or restore the signer (Secret Manager documentation). Keep these long-lived trust containers independent of the VM switch or protect them from destruction.
- Running containers retain old keys

On an existing VM, rotating trust through startup replaces the host PEM files, but the running API and worker containers retain file bind mounts to the old files. Startup restarts the release watcher, not those containers; without a changed release, they keep using stale keys while the host has the new ones. This can break admission or receipt verification when the signer rotates.
- New function lacks docstring

The new `install_runner_trust` function has no docstring. The repository requires one for every function, so this requirement must be satisfied before merging.

Context Used: CLAUDE.md (source)

Note: If this suggestion doesn't match your team's coding style, reply to this and let me know. I'll remember it for next time!
- Conflicting VM installation instructions

This paragraph says boot installs the publication PEM from Secret Manager, but the following commands still tell an operator to install that PEM manually on the VM. An operator following both instructions can install a file that boot later replaces. Remove the old commands or label them as a recovery procedure.
- Stop the release watcher before installing trust

When the documented `google_metadata_script_runner startup` command is run on an existing VM—or during a reboot—the already-enabled `ge-release.service` can remain or become active while this script runs. If either runner secret is unavailable or malformed, this call exits without reaching the final restart, but the existing watcher continues polling and can apply a pending release with the previous trust files (or, on the initial rollout, the previous Compose definition without these mounts). Stop the unit before provisioning or add systemd ordering so successful trust installation actually gates release activation.

## files/288b22f8-9a15-42ca-903c-9971bf5d488a/sha256-8a3b70c7a1df714845155f1c2__YKKkoUT/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/32cbfe81-0e27-4560-ab13-e4bcff57b48c/sha256-8a3b70c7a1df714845155f1c2__dVVL4vc/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/38ef31bc-11d2-4460-9b2f-ad18dea4fc3a/sha256-f9b409e08ab454d767304c9b0__xHLX85L/steps/validator/verifier/reward-details.json

- Verify clean Studio settings before launching

When Studio is changed directly after a prior successful load—for example, the same model is reloaded with a smaller context or fewer lanes—the endpoint props can still match the saved request, so `dirty` is false and this returns without contacting Studio. `modelSettings.save()` then resolves and the launcher creates the run; only the worker's post-submission live refresh discovers the drift and fails the newly created job. The launch path needs a live verification even when the form has no edits so a mismatch prevents submission as intended.
- Honor durable leases despite stale local jobs

In a worker process whose `load_jobs` map still contains a terminal `loaded` or `failed` job for this endpoint, a manual load started by the separate API process sets `studio_load_expires_at` but this condition ignores it merely because the key exists locally. Since the later `in_flight.state == "loading"` check also ignores that terminal job, the worker can admit a new run against the old loaded facts while the API is changing the model or its settings. Only an actively loading local job can plausibly supersede the durable lease; terminal registry entries must not bypass it.

Also reported as: Worker ignores API settings reservation once it has any past load job

The new reservation check skips the hold whenever `endpoint_id in load_jobs`. That map also keeps finished jobs: after a successful auto-load the job stays in the map with state "loaded". `_studio_load_outcome` only pops it on failure or when the alias is found unloaded again, and once the candidate row reads loaded it is never called. So after one auto-load on an endpoint, that worker stops honouring an API Save-settings reservation on it. The next check only blocks while its own job is `loading`, so the worker goes on admitting trials onto the model the API is about to drain and reload. That defeats the drain-before-reload guarantee, and those trials run against a changing context or lanes setting. Fix: exempt the endpoint only while this worker's own load is actually in flight.
- Preserve context facts when live status omits them

When `/v1/status` identifies the active model but omits either optional context field, these assignments overwrite previously probed non-null facts with `None`. A route with a frozen context is then rejected as drifted from its saved value to `None`, and if both values are erased a later automatic load without saved preferences can fall back to 4096 instead of the known model context. Preserve the stored values when the live response is unknown, as `refresh_endpoint` already does for these fields.
- Register Studio settings for self-hosted judges

The new pre-submit save registry is connected only to `AgentSelector`, whose settings forms are rendered for target cards, while the adjacent `JudgeControls` has no corresponding registration. A Studio model selected solely as the self-hosted judge is nevertheless a load-bearing route—the existing `studioLoadNotices` explicitly includes `judgeAlias`—so its saved settings are not applied or verified until worker admission after the run has already been created. Include the selected Studio judge in the same pre-submit settings workflow as entry models. CLAUDE.mdL14-L14
- Security: Avoid waiting on endpoints under the global admission lock

An authenticated endpoint owner can stall admissions for every tenant by starting a slow `refresh` on their Studio endpoint and then calling `load`. These new lines take the database-wide worker admission lock before `_lock()` waits for that endpoint, while `refresh_endpoint()` holds the endpoint lock across probing the owner-controlled server. Workers use the same key for count-and-claim, so repeated paired requests keep queued jobs from starting. Authentication and the probe timeout only constrain who can trigger this and each hold's duration. Do endpoint/network work before the global lock, or use a nonblocking endpoint lock and keep the global critical section DB-only.

Also reported as: One global advisory lock serializes every load across all endpoints and users.

The `pg_advisory_xact_lock` key is constant (`0x474521`). The request transaction holds the lock until commit. `begin_load` also awaits `_target` while it holds the lock. `_target` makes an external network probe. A slow or unreachable Studio endpoint therefore blocks loads for every other user, and blocks worker auto-loads, until that probe times out. Derive the lock key from `endpoint_id` so that only loads on the same endpoint wait for each other. The row lock from `_lock` already serializes the same endpoint, so check whether the global lock is needed at all.

✅ Confirmed as addressed by @davidbzyk

## files/3ac10f7b-3b48-4786-859a-c2470bfd8112/sha256-5e809eb1fa662b85e5634f441__vbqSAbg/steps/validator/verifier/reward-details.json

- Worker signing key exposed

The new grant lets the VM's runtime service account read the admission private key. The API and identity-sync containers use host networking and are not covered by the web-only metadata restriction, so a compromised API container can obtain that account's token and read the worker-only key directly from Secret Manager. It could then mint build admissions despite not mounting the key file. How this was verified: The API can reach the VM metadata token, and that token's service account is granted access to the admission private-key secret.

Also reported as: Keep the admission private key out of the shared VM identity

This grant is to the VM-wide runtime service account, not specifically to the worker container. The API and identity-sync containers also run under that VM with host networking and can reach the metadata token endpoint—the nftables rule blocks only the web container's UID—so an API compromise can mint a runtime token and read `ge-main-runner-admission-private` directly from Secret Manager despite not mounting the file. That key permits forging build admissions accepted by the trusted signer; isolate the evaluator behind a distinct workload identity or provision the key without leaving its secret readable by the shared runtime account.
- Disabling VM removes signer secrets

If `main_vm_enabled` is turned off, Terraform removes all four new secret containers, including the two reserved for the independent signer. Their PEM versions were uploaded outside Terraform state, so turning the VM back on cannot restore those versions; the signer requires a manual recovery upload.

Also reported as: Preserve runner authority secrets when disabling the VM

Setting the documented `main_vm_enabled` switch to `false` makes this `for_each` empty, so the next apply deletes all four Secret Manager containers and every uploaded key version, including the signer-only publication private key and admission public key. Secret deletion is irreversible and includes all versions, so an ordinary VM teardown can destroy the stable authority needed to verify existing publications or restore the signer (Secret Manager documentation). Keep these long-lived trust containers independent of the VM switch or protect them from destruction.
- Running containers retain old keys

On an existing VM, rotating trust through startup replaces the host PEM files, but the running API and worker containers retain file bind mounts to the old files. Startup restarts the release watcher, not those containers; without a changed release, they keep using stale keys while the host has the new ones. This can break admission or receipt verification when the signer rotates.
- New function lacks docstring

The new `install_runner_trust` function has no docstring. The repository requires one for every function, so this requirement must be satisfied before merging.

Context Used: CLAUDE.md (source)

Note: If this suggestion doesn't match your team's coding style, reply to this and let me know. I'll remember it for next time!
- Conflicting VM installation instructions

This paragraph says boot installs the publication PEM from Secret Manager, but the following commands still tell an operator to install that PEM manually on the VM. An operator following both instructions can install a file that boot later replaces. Remove the old commands or label them as a recovery procedure.
- Stop the release watcher before installing trust

When the documented `google_metadata_script_runner startup` command is run on an existing VM—or during a reboot—the already-enabled `ge-release.service` can remain or become active while this script runs. If either runner secret is unavailable or malformed, this call exits without reaching the final restart, but the existing watcher continues polling and can apply a pending release with the previous trust files (or, on the initial rollout, the previous Compose definition without these mounts). Stop the unit before provisioning or add systemd ordering so successful trust installation actually gates release activation.

## files/3b89ecb1-4df0-4b11-867b-507d60dbebda/sha256-4d67afff7c5cbad0512b436db__NqgBDVM/steps/validator/verifier/reward-details.json

- Keep completed rounds reachable beyond the page cap

When a benchmark has more than `settings.max_page_size` completed rounds (500 by default), the API clamps this request while still reporting the larger `page.total`; with the offset fixed at zero and the completed-round navigation removed, every row after the first 500 becomes unreachable. Preserve pagination controls or explicitly fetch all pages before rendering the combined table.
- Restore a unique key for leaderboard rows

When two contributors complete the same round for the same configuration, both rows have this identical key because the service groups rows by configuration, submitter, and round number but omits the submitter from the response. React can therefore reuse or reconcile the wrong `<tr>` when scores reorder or the query refreshes; retain an index component as before or expose a stable unique row identifier.

Also reported as: Use a submitter-scoped identifier in the row key.

The leaderboard groups completed rounds by `config_digest`, `round_submitter`, and `round_number`. Different submitters can therefore produce rows with the same `configuration.digest` and `roundNumber`. The API omits `round_submitter`, so the page creates duplicate React keys.

Expose a stable, non-sensitive row identifier that incorporates `round_submitter`, or include an equivalent discriminator in the key. The collision can affect React reconciliation, but the evidence supports a localized rendering issue, not a major data-integrity or workflow failure.
- Recover when the incomplete-round offset becomes stale

When the user is viewing the last incomplete round and that round becomes complete before the focus-triggered refetch, the saved offset can move past the new total; the API then returns `nearestIncompleteRound: null` even if earlier incomplete rounds remain. This conditional hides both the round and its navigation, leaving those remaining rounds inaccessible until the leaderboard is unmounted, so reset or clamp the offset when the requested page is empty.

Also reported as: Recover an invalid incomplete-round offset.

If the selected last incomplete round completes, a stale-query refetch can return a smaller total and no selected round. The component then hides both navigation buttons while retaining the invalid `incompleteOffset`. Clamp the offset to the new total, or reset it to `0` when no incomplete rounds remain.

✅ Confirmed as addressed by @davidbzyk

## files/3d401670-876c-4d31-964b-6c14130df9e5/sha256-877351a28a67464d9df02ae4c__vt87TdQ/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/41fd5d29-99bd-4221-a6c4-8704c4d76149/sha256-f7e2f8c6003873ca8883cc1cd__CJJSW4s/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/497d1e34-af65-4576-8127-be78b8ef5edb/sha256-877351a28a67464d9df02ae4c__JQ3cU3Y/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/4b1f7994-5b5f-4564-9cc4-1c5ee2f36c87/sha256-4d67afff7c5cbad0512b436db__jQk8bJV/steps/validator/verifier/reward-details.json

- Keep completed rounds reachable beyond the page cap

When a benchmark has more than `settings.max_page_size` completed rounds (500 by default), the API clamps this request while still reporting the larger `page.total`; with the offset fixed at zero and the completed-round navigation removed, every row after the first 500 becomes unreachable. Preserve pagination controls or explicitly fetch all pages before rendering the combined table.
- Restore a unique key for leaderboard rows

When two contributors complete the same round for the same configuration, both rows have this identical key because the service groups rows by configuration, submitter, and round number but omits the submitter from the response. React can therefore reuse or reconcile the wrong `<tr>` when scores reorder or the query refreshes; retain an index component as before or expose a stable unique row identifier.

Also reported as: Use a submitter-scoped identifier in the row key.

The leaderboard groups completed rounds by `config_digest`, `round_submitter`, and `round_number`. Different submitters can therefore produce rows with the same `configuration.digest` and `roundNumber`. The API omits `round_submitter`, so the page creates duplicate React keys.

Expose a stable, non-sensitive row identifier that incorporates `round_submitter`, or include an equivalent discriminator in the key. The collision can affect React reconciliation, but the evidence supports a localized rendering issue, not a major data-integrity or workflow failure.
- Recover when the incomplete-round offset becomes stale

When the user is viewing the last incomplete round and that round becomes complete before the focus-triggered refetch, the saved offset can move past the new total; the API then returns `nearestIncompleteRound: null` even if earlier incomplete rounds remain. This conditional hides both the round and its navigation, leaving those remaining rounds inaccessible until the leaderboard is unmounted, so reset or clamp the offset when the requested page is empty.

Also reported as: Recover an invalid incomplete-round offset.

If the selected last incomplete round completes, a stale-query refetch can return a smaller total and no selected round. The component then hides both navigation buttons while retaining the invalid `incompleteOffset`. Clamp the offset to the new total, or reset it to `0` when no incomplete rounds remain.

✅ Confirmed as addressed by @davidbzyk

## files/5061fe96-92e9-42fe-8e9c-a08299415353/sha256-877351a28a67464d9df02ae4c__siufUsw/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/53a65f80-b2cb-4f86-9b77-b977a5cb6ceb/sha256-f9b409e08ab454d767304c9b0__soW8Caj/steps/validator/verifier/reward-details.json

- Verify clean Studio settings before launching

When Studio is changed directly after a prior successful load—for example, the same model is reloaded with a smaller context or fewer lanes—the endpoint props can still match the saved request, so `dirty` is false and this returns without contacting Studio. `modelSettings.save()` then resolves and the launcher creates the run; only the worker's post-submission live refresh discovers the drift and fails the newly created job. The launch path needs a live verification even when the form has no edits so a mismatch prevents submission as intended.
- Honor durable leases despite stale local jobs

In a worker process whose `load_jobs` map still contains a terminal `loaded` or `failed` job for this endpoint, a manual load started by the separate API process sets `studio_load_expires_at` but this condition ignores it merely because the key exists locally. Since the later `in_flight.state == "loading"` check also ignores that terminal job, the worker can admit a new run against the old loaded facts while the API is changing the model or its settings. Only an actively loading local job can plausibly supersede the durable lease; terminal registry entries must not bypass it.

Also reported as: Worker ignores API settings reservation once it has any past load job

The new reservation check skips the hold whenever `endpoint_id in load_jobs`. That map also keeps finished jobs: after a successful auto-load the job stays in the map with state "loaded". `_studio_load_outcome` only pops it on failure or when the alias is found unloaded again, and once the candidate row reads loaded it is never called. So after one auto-load on an endpoint, that worker stops honouring an API Save-settings reservation on it. The next check only blocks while its own job is `loading`, so the worker goes on admitting trials onto the model the API is about to drain and reload. That defeats the drain-before-reload guarantee, and those trials run against a changing context or lanes setting. Fix: exempt the endpoint only while this worker's own load is actually in flight.
- Preserve context facts when live status omits them

When `/v1/status` identifies the active model but omits either optional context field, these assignments overwrite previously probed non-null facts with `None`. A route with a frozen context is then rejected as drifted from its saved value to `None`, and if both values are erased a later automatic load without saved preferences can fall back to 4096 instead of the known model context. Preserve the stored values when the live response is unknown, as `refresh_endpoint` already does for these fields.
- Register Studio settings for self-hosted judges

The new pre-submit save registry is connected only to `AgentSelector`, whose settings forms are rendered for target cards, while the adjacent `JudgeControls` has no corresponding registration. A Studio model selected solely as the self-hosted judge is nevertheless a load-bearing route—the existing `studioLoadNotices` explicitly includes `judgeAlias`—so its saved settings are not applied or verified until worker admission after the run has already been created. Include the selected Studio judge in the same pre-submit settings workflow as entry models. CLAUDE.mdL14-L14
- Security: Avoid waiting on endpoints under the global admission lock

An authenticated endpoint owner can stall admissions for every tenant by starting a slow `refresh` on their Studio endpoint and then calling `load`. These new lines take the database-wide worker admission lock before `_lock()` waits for that endpoint, while `refresh_endpoint()` holds the endpoint lock across probing the owner-controlled server. Workers use the same key for count-and-claim, so repeated paired requests keep queued jobs from starting. Authentication and the probe timeout only constrain who can trigger this and each hold's duration. Do endpoint/network work before the global lock, or use a nonblocking endpoint lock and keep the global critical section DB-only.

Also reported as: One global advisory lock serializes every load across all endpoints and users.

The `pg_advisory_xact_lock` key is constant (`0x474521`). The request transaction holds the lock until commit. `begin_load` also awaits `_target` while it holds the lock. `_target` makes an external network probe. A slow or unreachable Studio endpoint therefore blocks loads for every other user, and blocks worker auto-loads, until that probe times out. Derive the lock key from `endpoint_id` so that only loads on the same endpoint wait for each other. The row lock from `_lock` already serializes the same endpoint, so check whether the global lock is needed at all.

✅ Confirmed as addressed by @davidbzyk

## files/5503ae36-77c3-495c-a1ab-002f5b15702f/sha256-96181802772ed797abe97fabd__5Jw5Kxz/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/58b7345e-f150-406c-a652-4cea050d6ef0/sha256-96181802772ed797abe97fabd__KwzFj9k/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/5a5da965-7d56-44ba-8fc6-94189bbfe50e/sha256-1d335509e57285868a63f391a__ii65WWT/steps/validator/verifier/reward-details.json

- KeyError will be raised if hosted metadata exists but lacks the 'contract' key

The `hosted_metadata()` function validates the JSON is a dict but doesn't check for required keys.

```python
metadata = hosted_metadata()
if metadata and "contract" in metadata:
    return metadata["contract"]
return runner_contract_digest()
```

Without this fix, a malformed `runner-contract.json` file will crash the worker on startup.
- Security: Authenticate runner publications before adoption

When an attacker can push to the configured runner repository and the AWS worker needs a new toolchain contract, this branch replaces the deployment's digest-pinned runner with the predictable `toolchain-*` publication solely because attacker-controlled OCI labels and Entrypoint match. `compatible_publication()` checks no signature, attestation, or trusted build receipt, and the build activity also returns an existing tag without building the requested commit. The adopted digest is then run with each phase role and a writable Docker socket, exposing agent/judge secrets and result integrity. Require builder-authenticated provenance bound to the digest before adoption.
- Re-run preparation for already queued VM jobs

When a VM job was already waiting with `wait_reason == "capacity"` before a toolchain deployment, its workflow remains in `ADMIT`, but this condition prevents `mark_waiting()` from changing it to `runner_image`. The dispatcher can therefore admit it without starting preparation; if no compatible publication exists yet, the newly deployed worker rejects the stale image at launch instead of automatically building it. Pending VM rows already carrying an admissible wait reason need to pass through the new preparation gate too.
- Preserve the grader phase during runner preparation

When the toolchain changes after the agent VM finishes, the grader transition sets `runner_pending`, but this early hold result causes `run_group_phase_stage()` to return `("agent", PREPARING_RUNNER)` before it parses the existing handle. Such runs are therefore reported in the wrong phase while waiting for the grader image; the runner hold should retain the phase from the handle for already-running jobs.
- Ignore disabled AWS regions when selecting the repository

AWS readiness and execution intentionally use only enabled regions, and `AwsBatchSettings.missing()` likewise does not validate disabled regions, but this property inspects every entry saved in `_original_images`. A retained disabled region with an empty or different runner repository therefore makes preparation fail with “must share” even when every enabled region is consistently configured. Derive the repository from `self.regions` or otherwise filter the original map to enabled regions.
- Terminalize permanent phase-preparation errors

At an agent-to-grader boundary, `_prepare_runner_image()` can raise an ordinary `ValueError` for permanent faults such as unavailable source metadata, an invalid repository, or an unrelated configuration refusal. This block handles only `RunnerPreparationFailed`, so those errors fall into the generic status-check handler below and leave the job `RUNNING`; every later poll repeats the same deterministic error indefinitely instead of cancelling and terminalizing the job as `runner_image_preparation_failed`.
- Probe the current image instead of cached readiness

The preparation gate uses the runners' readiness-cached contract methods, whose results remain valid in memory for 60 seconds. For the mutable GCP runner tag, if the tag is deleted or repointed after a cached green result, a newly submitted job clears its `runner_image` hold here without observing the mismatch; the launch then discovers the stale image and is nacked as a runner transport failure, consuming an attempt rather than starting preparation. Use an uncached launch probe for this correctness gate, leaving the cache only for readiness endpoints.
- Adopt intended GCP jobs before preparing another image

In the crash window after `_create()` persists `advance_pending` and the provider accepts the Batch job but before `_adopt()` records `job_name`, the next status poll must run `_adopt_intended()` to recover that live job. This new guard runs first, so a toolchain change can hold observation for the entire build; worse, if preparation fails permanently, the worker invokes `cancel()`, which sees no `job_name`, terminalizes the handle, and can leave the already-created Batch job running untracked. Recover an intended external job before applying the guard that only governs genuinely new creates.
- Require a manifest-specific 404 before rebuilding

This classifies any `404` anywhere in Buildx's stderr as a missing image, although the command can also report 404s from authentication/token endpoints or other registry requests. In those cases `_inspect()` violates its stated outage behavior and starts an expensive build instead of retrying the registry fault, potentially exhausting the preparation retry/deadline budget. Only diagnostics that identify the requested manifest or exact reference as absent should return `None`.

## files/5afa32ee-5376-4cae-9c3b-4b1c63ae7ad9/sha256-c0f05127ba1a859a6202ff262__cSDjPEo/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/5f2eccf7-5cfd-4a40-a924-7587ee722041/sha256-2f62654b3d7fb145ca74b7470__ERiRCXD/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/5f57d216-5f0d-4a02-8520-2e81fc0cb332/sha256-8a3b70c7a1df714845155f1c2__CP6LujB/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/64ed101b-2112-4109-a2c2-7ef7181e194f/sha256-1d335509e57285868a63f391a__i7FxyBx/steps/validator/verifier/reward-details.json

- KeyError will be raised if hosted metadata exists but lacks the 'contract' key

The `hosted_metadata()` function validates the JSON is a dict but doesn't check for required keys.

```python
metadata = hosted_metadata()
if metadata and "contract" in metadata:
    return metadata["contract"]
return runner_contract_digest()
```

Without this fix, a malformed `runner-contract.json` file will crash the worker on startup.
- Security: Authenticate runner publications before adoption

When an attacker can push to the configured runner repository and the AWS worker needs a new toolchain contract, this branch replaces the deployment's digest-pinned runner with the predictable `toolchain-*` publication solely because attacker-controlled OCI labels and Entrypoint match. `compatible_publication()` checks no signature, attestation, or trusted build receipt, and the build activity also returns an existing tag without building the requested commit. The adopted digest is then run with each phase role and a writable Docker socket, exposing agent/judge secrets and result integrity. Require builder-authenticated provenance bound to the digest before adoption.
- Re-run preparation for already queued VM jobs

When a VM job was already waiting with `wait_reason == "capacity"` before a toolchain deployment, its workflow remains in `ADMIT`, but this condition prevents `mark_waiting()` from changing it to `runner_image`. The dispatcher can therefore admit it without starting preparation; if no compatible publication exists yet, the newly deployed worker rejects the stale image at launch instead of automatically building it. Pending VM rows already carrying an admissible wait reason need to pass through the new preparation gate too.
- Preserve the grader phase during runner preparation

When the toolchain changes after the agent VM finishes, the grader transition sets `runner_pending`, but this early hold result causes `run_group_phase_stage()` to return `("agent", PREPARING_RUNNER)` before it parses the existing handle. Such runs are therefore reported in the wrong phase while waiting for the grader image; the runner hold should retain the phase from the handle for already-running jobs.
- Ignore disabled AWS regions when selecting the repository

AWS readiness and execution intentionally use only enabled regions, and `AwsBatchSettings.missing()` likewise does not validate disabled regions, but this property inspects every entry saved in `_original_images`. A retained disabled region with an empty or different runner repository therefore makes preparation fail with “must share” even when every enabled region is consistently configured. Derive the repository from `self.regions` or otherwise filter the original map to enabled regions.
- Terminalize permanent phase-preparation errors

At an agent-to-grader boundary, `_prepare_runner_image()` can raise an ordinary `ValueError` for permanent faults such as unavailable source metadata, an invalid repository, or an unrelated configuration refusal. This block handles only `RunnerPreparationFailed`, so those errors fall into the generic status-check handler below and leave the job `RUNNING`; every later poll repeats the same deterministic error indefinitely instead of cancelling and terminalizing the job as `runner_image_preparation_failed`.
- Probe the current image instead of cached readiness

The preparation gate uses the runners' readiness-cached contract methods, whose results remain valid in memory for 60 seconds. For the mutable GCP runner tag, if the tag is deleted or repointed after a cached green result, a newly submitted job clears its `runner_image` hold here without observing the mismatch; the launch then discovers the stale image and is nacked as a runner transport failure, consuming an attempt rather than starting preparation. Use an uncached launch probe for this correctness gate, leaving the cache only for readiness endpoints.
- Adopt intended GCP jobs before preparing another image

In the crash window after `_create()` persists `advance_pending` and the provider accepts the Batch job but before `_adopt()` records `job_name`, the next status poll must run `_adopt_intended()` to recover that live job. This new guard runs first, so a toolchain change can hold observation for the entire build; worse, if preparation fails permanently, the worker invokes `cancel()`, which sees no `job_name`, terminalizes the handle, and can leave the already-created Batch job running untracked. Recover an intended external job before applying the guard that only governs genuinely new creates.
- Require a manifest-specific 404 before rebuilding

This classifies any `404` anywhere in Buildx's stderr as a missing image, although the command can also report 404s from authentication/token endpoints or other registry requests. In those cases `_inspect()` violates its stated outage behavior and starts an expensive build instead of retrying the registry fault, potentially exhausting the preparation retry/deadline budget. Only diagnostics that identify the requested manifest or exact reference as absent should return `None`.

## files/66881df4-9cb4-4bee-8e9d-8ef84be6a8de/sha256-96181802772ed797abe97fabd__BAvJAeS/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/6ae4a370-996e-4343-ba9a-9bf44dfa0cca/sha256-2f62654b3d7fb145ca74b7470__yPrK7DZ/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/6c25f9d2-450a-4588-a7e3-573a31eb679c/sha256-2f62654b3d7fb145ca74b7470__ic2KVt8/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/75e79792-0014-412a-afa0-b86757dc3089/sha256-877351a28a67464d9df02ae4c__feXsb2e/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/882aedac-c75b-41ce-a091-bc6534c06b80/sha256-2f62654b3d7fb145ca74b7470__yvHhnUG/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/920d033f-6008-4940-9fbb-19c6757a8739/sha256-f9b409e08ab454d767304c9b0__3C455Et/steps/validator/verifier/reward-details.json

- Verify clean Studio settings before launching

When Studio is changed directly after a prior successful load—for example, the same model is reloaded with a smaller context or fewer lanes—the endpoint props can still match the saved request, so `dirty` is false and this returns without contacting Studio. `modelSettings.save()` then resolves and the launcher creates the run; only the worker's post-submission live refresh discovers the drift and fails the newly created job. The launch path needs a live verification even when the form has no edits so a mismatch prevents submission as intended.
- Honor durable leases despite stale local jobs

In a worker process whose `load_jobs` map still contains a terminal `loaded` or `failed` job for this endpoint, a manual load started by the separate API process sets `studio_load_expires_at` but this condition ignores it merely because the key exists locally. Since the later `in_flight.state == "loading"` check also ignores that terminal job, the worker can admit a new run against the old loaded facts while the API is changing the model or its settings. Only an actively loading local job can plausibly supersede the durable lease; terminal registry entries must not bypass it.

Also reported as: Worker ignores API settings reservation once it has any past load job

The new reservation check skips the hold whenever `endpoint_id in load_jobs`. That map also keeps finished jobs: after a successful auto-load the job stays in the map with state "loaded". `_studio_load_outcome` only pops it on failure or when the alias is found unloaded again, and once the candidate row reads loaded it is never called. So after one auto-load on an endpoint, that worker stops honouring an API Save-settings reservation on it. The next check only blocks while its own job is `loading`, so the worker goes on admitting trials onto the model the API is about to drain and reload. That defeats the drain-before-reload guarantee, and those trials run against a changing context or lanes setting. Fix: exempt the endpoint only while this worker's own load is actually in flight.
- Preserve context facts when live status omits them

When `/v1/status` identifies the active model but omits either optional context field, these assignments overwrite previously probed non-null facts with `None`. A route with a frozen context is then rejected as drifted from its saved value to `None`, and if both values are erased a later automatic load without saved preferences can fall back to 4096 instead of the known model context. Preserve the stored values when the live response is unknown, as `refresh_endpoint` already does for these fields.
- Register Studio settings for self-hosted judges

The new pre-submit save registry is connected only to `AgentSelector`, whose settings forms are rendered for target cards, while the adjacent `JudgeControls` has no corresponding registration. A Studio model selected solely as the self-hosted judge is nevertheless a load-bearing route—the existing `studioLoadNotices` explicitly includes `judgeAlias`—so its saved settings are not applied or verified until worker admission after the run has already been created. Include the selected Studio judge in the same pre-submit settings workflow as entry models. CLAUDE.mdL14-L14
- Security: Avoid waiting on endpoints under the global admission lock

An authenticated endpoint owner can stall admissions for every tenant by starting a slow `refresh` on their Studio endpoint and then calling `load`. These new lines take the database-wide worker admission lock before `_lock()` waits for that endpoint, while `refresh_endpoint()` holds the endpoint lock across probing the owner-controlled server. Workers use the same key for count-and-claim, so repeated paired requests keep queued jobs from starting. Authentication and the probe timeout only constrain who can trigger this and each hold's duration. Do endpoint/network work before the global lock, or use a nonblocking endpoint lock and keep the global critical section DB-only.

Also reported as: One global advisory lock serializes every load across all endpoints and users.

The `pg_advisory_xact_lock` key is constant (`0x474521`). The request transaction holds the lock until commit. `begin_load` also awaits `_target` while it holds the lock. `_target` makes an external network probe. A slow or unreachable Studio endpoint therefore blocks loads for every other user, and blocks worker auto-loads, until that probe times out. Derive the lock key from `endpoint_id` so that only loads on the same endpoint wait for each other. The row lock from `_lock` already serializes the same endpoint, so check whether the global lock is needed at all.

✅ Confirmed as addressed by @davidbzyk

## files/937ba298-0751-4ad4-b6d9-330842726807/sha256-5e809eb1fa662b85e5634f441__4bE9FyH/steps/validator/verifier/reward-details.json

- Worker signing key exposed

The new grant lets the VM's runtime service account read the admission private key. The API and identity-sync containers use host networking and are not covered by the web-only metadata restriction, so a compromised API container can obtain that account's token and read the worker-only key directly from Secret Manager. It could then mint build admissions despite not mounting the key file. How this was verified: The API can reach the VM metadata token, and that token's service account is granted access to the admission private-key secret.

Also reported as: Keep the admission private key out of the shared VM identity

This grant is to the VM-wide runtime service account, not specifically to the worker container. The API and identity-sync containers also run under that VM with host networking and can reach the metadata token endpoint—the nftables rule blocks only the web container's UID—so an API compromise can mint a runtime token and read `ge-main-runner-admission-private` directly from Secret Manager despite not mounting the file. That key permits forging build admissions accepted by the trusted signer; isolate the evaluator behind a distinct workload identity or provision the key without leaving its secret readable by the shared runtime account.
- Disabling VM removes signer secrets

If `main_vm_enabled` is turned off, Terraform removes all four new secret containers, including the two reserved for the independent signer. Their PEM versions were uploaded outside Terraform state, so turning the VM back on cannot restore those versions; the signer requires a manual recovery upload.

Also reported as: Preserve runner authority secrets when disabling the VM

Setting the documented `main_vm_enabled` switch to `false` makes this `for_each` empty, so the next apply deletes all four Secret Manager containers and every uploaded key version, including the signer-only publication private key and admission public key. Secret deletion is irreversible and includes all versions, so an ordinary VM teardown can destroy the stable authority needed to verify existing publications or restore the signer (Secret Manager documentation). Keep these long-lived trust containers independent of the VM switch or protect them from destruction.
- Running containers retain old keys

On an existing VM, rotating trust through startup replaces the host PEM files, but the running API and worker containers retain file bind mounts to the old files. Startup restarts the release watcher, not those containers; without a changed release, they keep using stale keys while the host has the new ones. This can break admission or receipt verification when the signer rotates.
- New function lacks docstring

The new `install_runner_trust` function has no docstring. The repository requires one for every function, so this requirement must be satisfied before merging.

Context Used: CLAUDE.md (source)

Note: If this suggestion doesn't match your team's coding style, reply to this and let me know. I'll remember it for next time!
- Conflicting VM installation instructions

This paragraph says boot installs the publication PEM from Secret Manager, but the following commands still tell an operator to install that PEM manually on the VM. An operator following both instructions can install a file that boot later replaces. Remove the old commands or label them as a recovery procedure.
- Stop the release watcher before installing trust

When the documented `google_metadata_script_runner startup` command is run on an existing VM—or during a reboot—the already-enabled `ge-release.service` can remain or become active while this script runs. If either runner secret is unavailable or malformed, this call exits without reaching the final restart, but the existing watcher continues polling and can apply a pending release with the previous trust files (or, on the initial rollout, the previous Compose definition without these mounts). Stop the unit before provisioning or add systemd ordering so successful trust installation actually gates release activation.

## files/94d14360-458f-447d-b3f5-da946b50cb59/sha256-96181802772ed797abe97fabd__Mzeyqdw/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/a4a344d6-93ce-4f86-9993-1947393db751/sha256-f7e2f8c6003873ca8883cc1cd__PtmboYv/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/b24b9317-131a-45ea-aa5b-462919092da0/sha256-c0f05127ba1a859a6202ff262__DPFQMcm/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/b52ebb9d-3d54-4a69-998e-de53969580ab/sha256-877351a28a67464d9df02ae4c__sJUNaGv/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/b8b0f456-858a-433f-88e8-94eb59203d90/sha256-1d335509e57285868a63f391a__yBixbSf/steps/validator/verifier/reward-details.json

- KeyError will be raised if hosted metadata exists but lacks the 'contract' key

The `hosted_metadata()` function validates the JSON is a dict but doesn't check for required keys.

```python
metadata = hosted_metadata()
if metadata and "contract" in metadata:
    return metadata["contract"]
return runner_contract_digest()
```

Without this fix, a malformed `runner-contract.json` file will crash the worker on startup.
- Security: Authenticate runner publications before adoption

When an attacker can push to the configured runner repository and the AWS worker needs a new toolchain contract, this branch replaces the deployment's digest-pinned runner with the predictable `toolchain-*` publication solely because attacker-controlled OCI labels and Entrypoint match. `compatible_publication()` checks no signature, attestation, or trusted build receipt, and the build activity also returns an existing tag without building the requested commit. The adopted digest is then run with each phase role and a writable Docker socket, exposing agent/judge secrets and result integrity. Require builder-authenticated provenance bound to the digest before adoption.
- Re-run preparation for already queued VM jobs

When a VM job was already waiting with `wait_reason == "capacity"` before a toolchain deployment, its workflow remains in `ADMIT`, but this condition prevents `mark_waiting()` from changing it to `runner_image`. The dispatcher can therefore admit it without starting preparation; if no compatible publication exists yet, the newly deployed worker rejects the stale image at launch instead of automatically building it. Pending VM rows already carrying an admissible wait reason need to pass through the new preparation gate too.
- Preserve the grader phase during runner preparation

When the toolchain changes after the agent VM finishes, the grader transition sets `runner_pending`, but this early hold result causes `run_group_phase_stage()` to return `("agent", PREPARING_RUNNER)` before it parses the existing handle. Such runs are therefore reported in the wrong phase while waiting for the grader image; the runner hold should retain the phase from the handle for already-running jobs.
- Ignore disabled AWS regions when selecting the repository

AWS readiness and execution intentionally use only enabled regions, and `AwsBatchSettings.missing()` likewise does not validate disabled regions, but this property inspects every entry saved in `_original_images`. A retained disabled region with an empty or different runner repository therefore makes preparation fail with “must share” even when every enabled region is consistently configured. Derive the repository from `self.regions` or otherwise filter the original map to enabled regions.
- Terminalize permanent phase-preparation errors

At an agent-to-grader boundary, `_prepare_runner_image()` can raise an ordinary `ValueError` for permanent faults such as unavailable source metadata, an invalid repository, or an unrelated configuration refusal. This block handles only `RunnerPreparationFailed`, so those errors fall into the generic status-check handler below and leave the job `RUNNING`; every later poll repeats the same deterministic error indefinitely instead of cancelling and terminalizing the job as `runner_image_preparation_failed`.
- Probe the current image instead of cached readiness

The preparation gate uses the runners' readiness-cached contract methods, whose results remain valid in memory for 60 seconds. For the mutable GCP runner tag, if the tag is deleted or repointed after a cached green result, a newly submitted job clears its `runner_image` hold here without observing the mismatch; the launch then discovers the stale image and is nacked as a runner transport failure, consuming an attempt rather than starting preparation. Use an uncached launch probe for this correctness gate, leaving the cache only for readiness endpoints.
- Adopt intended GCP jobs before preparing another image

In the crash window after `_create()` persists `advance_pending` and the provider accepts the Batch job but before `_adopt()` records `job_name`, the next status poll must run `_adopt_intended()` to recover that live job. This new guard runs first, so a toolchain change can hold observation for the entire build; worse, if preparation fails permanently, the worker invokes `cancel()`, which sees no `job_name`, terminalizes the handle, and can leave the already-created Batch job running untracked. Recover an intended external job before applying the guard that only governs genuinely new creates.
- Require a manifest-specific 404 before rebuilding

This classifies any `404` anywhere in Buildx's stderr as a missing image, although the command can also report 404s from authentication/token endpoints or other registry requests. In those cases `_inspect()` violates its stated outage behavior and starts an expensive build instead of retrying the registry fault, potentially exhausting the preparation retry/deadline budget. Only diagnostics that identify the requested manifest or exact reference as absent should return `None`.

## files/bf439e21-a315-44c0-8a80-05d4203788c3/sha256-8a3b70c7a1df714845155f1c2__LKQQBvd/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/d13152f6-a2b1-4eeb-b5d4-5f572e4ed556/sha256-c0f05127ba1a859a6202ff262__kiujqGn/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/d5f722ca-0ed9-41f3-86f4-e9fada25ef7f/sha256-5e809eb1fa662b85e5634f441__cmzXnzm/steps/validator/verifier/reward-details.json

- Worker signing key exposed

The new grant lets the VM's runtime service account read the admission private key. The API and identity-sync containers use host networking and are not covered by the web-only metadata restriction, so a compromised API container can obtain that account's token and read the worker-only key directly from Secret Manager. It could then mint build admissions despite not mounting the key file. How this was verified: The API can reach the VM metadata token, and that token's service account is granted access to the admission private-key secret.

Also reported as: Keep the admission private key out of the shared VM identity

This grant is to the VM-wide runtime service account, not specifically to the worker container. The API and identity-sync containers also run under that VM with host networking and can reach the metadata token endpoint—the nftables rule blocks only the web container's UID—so an API compromise can mint a runtime token and read `ge-main-runner-admission-private` directly from Secret Manager despite not mounting the file. That key permits forging build admissions accepted by the trusted signer; isolate the evaluator behind a distinct workload identity or provision the key without leaving its secret readable by the shared runtime account.
- Disabling VM removes signer secrets

If `main_vm_enabled` is turned off, Terraform removes all four new secret containers, including the two reserved for the independent signer. Their PEM versions were uploaded outside Terraform state, so turning the VM back on cannot restore those versions; the signer requires a manual recovery upload.

Also reported as: Preserve runner authority secrets when disabling the VM

Setting the documented `main_vm_enabled` switch to `false` makes this `for_each` empty, so the next apply deletes all four Secret Manager containers and every uploaded key version, including the signer-only publication private key and admission public key. Secret deletion is irreversible and includes all versions, so an ordinary VM teardown can destroy the stable authority needed to verify existing publications or restore the signer (Secret Manager documentation). Keep these long-lived trust containers independent of the VM switch or protect them from destruction.
- Running containers retain old keys

On an existing VM, rotating trust through startup replaces the host PEM files, but the running API and worker containers retain file bind mounts to the old files. Startup restarts the release watcher, not those containers; without a changed release, they keep using stale keys while the host has the new ones. This can break admission or receipt verification when the signer rotates.
- New function lacks docstring

The new `install_runner_trust` function has no docstring. The repository requires one for every function, so this requirement must be satisfied before merging.

Context Used: CLAUDE.md (source)

Note: If this suggestion doesn't match your team's coding style, reply to this and let me know. I'll remember it for next time!
- Conflicting VM installation instructions

This paragraph says boot installs the publication PEM from Secret Manager, but the following commands still tell an operator to install that PEM manually on the VM. An operator following both instructions can install a file that boot later replaces. Remove the old commands or label them as a recovery procedure.
- Stop the release watcher before installing trust

When the documented `google_metadata_script_runner startup` command is run on an existing VM—or during a reboot—the already-enabled `ge-release.service` can remain or become active while this script runs. If either runner secret is unavailable or malformed, this call exits without reaching the final restart, but the existing watcher continues polling and can apply a pending release with the previous trust files (or, on the initial rollout, the previous Compose definition without these mounts). Stop the unit before provisioning or add systemd ordering so successful trust installation actually gates release activation.

## files/d68e84a2-dea7-4ed8-9cb9-3407d33a594c/sha256-f7e2f8c6003873ca8883cc1cd__FEcmKDp/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/d99b1c63-7993-4357-a2c0-f5723f1d2ab6/sha256-1d335509e57285868a63f391a__kVLJhCK/steps/validator/verifier/reward-details.json

- KeyError will be raised if hosted metadata exists but lacks the 'contract' key

The `hosted_metadata()` function validates the JSON is a dict but doesn't check for required keys.

```python
metadata = hosted_metadata()
if metadata and "contract" in metadata:
    return metadata["contract"]
return runner_contract_digest()
```

Without this fix, a malformed `runner-contract.json` file will crash the worker on startup.
- Security: Authenticate runner publications before adoption

When an attacker can push to the configured runner repository and the AWS worker needs a new toolchain contract, this branch replaces the deployment's digest-pinned runner with the predictable `toolchain-*` publication solely because attacker-controlled OCI labels and Entrypoint match. `compatible_publication()` checks no signature, attestation, or trusted build receipt, and the build activity also returns an existing tag without building the requested commit. The adopted digest is then run with each phase role and a writable Docker socket, exposing agent/judge secrets and result integrity. Require builder-authenticated provenance bound to the digest before adoption.
- Re-run preparation for already queued VM jobs

When a VM job was already waiting with `wait_reason == "capacity"` before a toolchain deployment, its workflow remains in `ADMIT`, but this condition prevents `mark_waiting()` from changing it to `runner_image`. The dispatcher can therefore admit it without starting preparation; if no compatible publication exists yet, the newly deployed worker rejects the stale image at launch instead of automatically building it. Pending VM rows already carrying an admissible wait reason need to pass through the new preparation gate too.
- Preserve the grader phase during runner preparation

When the toolchain changes after the agent VM finishes, the grader transition sets `runner_pending`, but this early hold result causes `run_group_phase_stage()` to return `("agent", PREPARING_RUNNER)` before it parses the existing handle. Such runs are therefore reported in the wrong phase while waiting for the grader image; the runner hold should retain the phase from the handle for already-running jobs.
- Ignore disabled AWS regions when selecting the repository

AWS readiness and execution intentionally use only enabled regions, and `AwsBatchSettings.missing()` likewise does not validate disabled regions, but this property inspects every entry saved in `_original_images`. A retained disabled region with an empty or different runner repository therefore makes preparation fail with “must share” even when every enabled region is consistently configured. Derive the repository from `self.regions` or otherwise filter the original map to enabled regions.
- Terminalize permanent phase-preparation errors

At an agent-to-grader boundary, `_prepare_runner_image()` can raise an ordinary `ValueError` for permanent faults such as unavailable source metadata, an invalid repository, or an unrelated configuration refusal. This block handles only `RunnerPreparationFailed`, so those errors fall into the generic status-check handler below and leave the job `RUNNING`; every later poll repeats the same deterministic error indefinitely instead of cancelling and terminalizing the job as `runner_image_preparation_failed`.
- Probe the current image instead of cached readiness

The preparation gate uses the runners' readiness-cached contract methods, whose results remain valid in memory for 60 seconds. For the mutable GCP runner tag, if the tag is deleted or repointed after a cached green result, a newly submitted job clears its `runner_image` hold here without observing the mismatch; the launch then discovers the stale image and is nacked as a runner transport failure, consuming an attempt rather than starting preparation. Use an uncached launch probe for this correctness gate, leaving the cache only for readiness endpoints.
- Adopt intended GCP jobs before preparing another image

In the crash window after `_create()` persists `advance_pending` and the provider accepts the Batch job but before `_adopt()` records `job_name`, the next status poll must run `_adopt_intended()` to recover that live job. This new guard runs first, so a toolchain change can hold observation for the entire build; worse, if preparation fails permanently, the worker invokes `cancel()`, which sees no `job_name`, terminalizes the handle, and can leave the already-created Batch job running untracked. Recover an intended external job before applying the guard that only governs genuinely new creates.
- Require a manifest-specific 404 before rebuilding

This classifies any `404` anywhere in Buildx's stderr as a missing image, although the command can also report 404s from authentication/token endpoints or other registry requests. In those cases `_inspect()` violates its stated outage behavior and starts an expensive build instead of retrying the registry fault, potentially exhausting the preparation retry/deadline budget. Only diagnostics that identify the requested manifest or exact reference as absent should return `None`.

## files/dc094774-7aca-4597-b360-095e56028ba7/sha256-c0f05127ba1a859a6202ff262__7mxEkxd/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/f46d81de-5d70-4cd9-8919-7cf9c82f4db8/sha256-2f62654b3d7fb145ca74b7470__jhRwygf/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/f924f35a-5998-487d-a3a3-22ad50ce3422/sha256-4d67afff7c5cbad0512b436db__Z2tmnPb/steps/validator/verifier/reward-details.json

- Keep completed rounds reachable beyond the page cap

When a benchmark has more than `settings.max_page_size` completed rounds (500 by default), the API clamps this request while still reporting the larger `page.total`; with the offset fixed at zero and the completed-round navigation removed, every row after the first 500 becomes unreachable. Preserve pagination controls or explicitly fetch all pages before rendering the combined table.
- Restore a unique key for leaderboard rows

When two contributors complete the same round for the same configuration, both rows have this identical key because the service groups rows by configuration, submitter, and round number but omits the submitter from the response. React can therefore reuse or reconcile the wrong `<tr>` when scores reorder or the query refreshes; retain an index component as before or expose a stable unique row identifier.

Also reported as: Use a submitter-scoped identifier in the row key.

The leaderboard groups completed rounds by `config_digest`, `round_submitter`, and `round_number`. Different submitters can therefore produce rows with the same `configuration.digest` and `roundNumber`. The API omits `round_submitter`, so the page creates duplicate React keys.

Expose a stable, non-sensitive row identifier that incorporates `round_submitter`, or include an equivalent discriminator in the key. The collision can affect React reconciliation, but the evidence supports a localized rendering issue, not a major data-integrity or workflow failure.
- Recover when the incomplete-round offset becomes stale

When the user is viewing the last incomplete round and that round becomes complete before the focus-triggered refetch, the saved offset can move past the new total; the API then returns `nearestIncompleteRound: null` even if earlier incomplete rounds remain. This conditional hides both the round and its navigation, leaving those remaining rounds inaccessible until the leaderboard is unmounted, so reset or clamp the offset when the requested page is empty.

Also reported as: Recover an invalid incomplete-round offset.

If the selected last incomplete round completes, a stale-query refetch can return a smaller total and no selected round. The component then hides both navigation buttons while retaining the invalid `incompleteOffset`. Clamp the offset to the new total, or reset it to `0` when no incomplete rounds remain.

✅ Confirmed as addressed by @davidbzyk

## files/fd583b62-dc02-4efa-abe3-c0bfb373aff9/sha256-4d67afff7c5cbad0512b436db__87PKwux/steps/validator/verifier/reward-details.json

- Keep completed rounds reachable beyond the page cap

When a benchmark has more than `settings.max_page_size` completed rounds (500 by default), the API clamps this request while still reporting the larger `page.total`; with the offset fixed at zero and the completed-round navigation removed, every row after the first 500 becomes unreachable. Preserve pagination controls or explicitly fetch all pages before rendering the combined table.
- Restore a unique key for leaderboard rows

When two contributors complete the same round for the same configuration, both rows have this identical key because the service groups rows by configuration, submitter, and round number but omits the submitter from the response. React can therefore reuse or reconcile the wrong `<tr>` when scores reorder or the query refreshes; retain an index component as before or expose a stable unique row identifier.

Also reported as: Use a submitter-scoped identifier in the row key.

The leaderboard groups completed rounds by `config_digest`, `round_submitter`, and `round_number`. Different submitters can therefore produce rows with the same `configuration.digest` and `roundNumber`. The API omits `round_submitter`, so the page creates duplicate React keys.

Expose a stable, non-sensitive row identifier that incorporates `round_submitter`, or include an equivalent discriminator in the key. The collision can affect React reconciliation, but the evidence supports a localized rendering issue, not a major data-integrity or workflow failure.
- Recover when the incomplete-round offset becomes stale

When the user is viewing the last incomplete round and that round becomes complete before the focus-triggered refetch, the saved offset can move past the new total; the API then returns `nearestIncompleteRound: null` even if earlier incomplete rounds remain. This conditional hides both the round and its navigation, leaving those remaining rounds inaccessible until the leaderboard is unmounted, so reset or clamp the offset when the requested page is empty.

Also reported as: Recover an invalid incomplete-round offset.

If the selected last incomplete round completes, a stale-query refetch can return a smaller total and no selected round. The component then hides both navigation buttons while retaining the invalid `incompleteOffset`. Clamp the offset to the new total, or reset it to `0` when no incomplete rounds remain.

✅ Confirmed as addressed by @davidbzyk

## files/ffb0cef8-f0e1-4bef-a5e5-b028bc94b93b/sha256-5e809eb1fa662b85e5634f441__fHnx4ta/steps/validator/verifier/reward-details.json

- Worker signing key exposed

The new grant lets the VM's runtime service account read the admission private key. The API and identity-sync containers use host networking and are not covered by the web-only metadata restriction, so a compromised API container can obtain that account's token and read the worker-only key directly from Secret Manager. It could then mint build admissions despite not mounting the key file. How this was verified: The API can reach the VM metadata token, and that token's service account is granted access to the admission private-key secret.

Also reported as: Keep the admission private key out of the shared VM identity

This grant is to the VM-wide runtime service account, not specifically to the worker container. The API and identity-sync containers also run under that VM with host networking and can reach the metadata token endpoint—the nftables rule blocks only the web container's UID—so an API compromise can mint a runtime token and read `ge-main-runner-admission-private` directly from Secret Manager despite not mounting the file. That key permits forging build admissions accepted by the trusted signer; isolate the evaluator behind a distinct workload identity or provision the key without leaving its secret readable by the shared runtime account.
- Disabling VM removes signer secrets

If `main_vm_enabled` is turned off, Terraform removes all four new secret containers, including the two reserved for the independent signer. Their PEM versions were uploaded outside Terraform state, so turning the VM back on cannot restore those versions; the signer requires a manual recovery upload.

Also reported as: Preserve runner authority secrets when disabling the VM

Setting the documented `main_vm_enabled` switch to `false` makes this `for_each` empty, so the next apply deletes all four Secret Manager containers and every uploaded key version, including the signer-only publication private key and admission public key. Secret deletion is irreversible and includes all versions, so an ordinary VM teardown can destroy the stable authority needed to verify existing publications or restore the signer (Secret Manager documentation). Keep these long-lived trust containers independent of the VM switch or protect them from destruction.
- Running containers retain old keys

On an existing VM, rotating trust through startup replaces the host PEM files, but the running API and worker containers retain file bind mounts to the old files. Startup restarts the release watcher, not those containers; without a changed release, they keep using stale keys while the host has the new ones. This can break admission or receipt verification when the signer rotates.
- New function lacks docstring

The new `install_runner_trust` function has no docstring. The repository requires one for every function, so this requirement must be satisfied before merging.

Context Used: CLAUDE.md (source)

Note: If this suggestion doesn't match your team's coding style, reply to this and let me know. I'll remember it for next time!
- Conflicting VM installation instructions

This paragraph says boot installs the publication PEM from Secret Manager, but the following commands still tell an operator to install that PEM manually on the VM. An operator following both instructions can install a file that boot later replaces. Remove the old commands or label them as a recovery procedure.
- Stop the release watcher before installing trust

When the documented `google_metadata_script_runner startup` command is run on an existing VM—or during a reboot—the already-enabled `ge-release.service` can remain or become active while this script runs. If either runner secret is unavailable or malformed, this call exits without reaching the final restart, but the existing watcher continues polling and can apply a pending release with the previous trust files (or, on the initial rollout, the previous Compose definition without these mounts). Stop the unit before provisioning or add systemd ordering so successful trust installation actually gates release activation.
