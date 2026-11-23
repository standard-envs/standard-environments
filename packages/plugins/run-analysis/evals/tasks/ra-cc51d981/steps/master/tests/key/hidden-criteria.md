# Hidden grading criteria of the analyzed tasks

Never shown to the agent under test. Grouped by the run file that holds them.
Each grader's own words: its criteria where the file keeps them, otherwise its rationale or
its checks. They show what the grader applied, never whether it was right.

## files/00373fe8-c3e4-4a85-af47-e8f922db4e88/sha256-8a3b70c7a1df714845155f1c2__cJ4y6bf/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/01b863c6-6cad-4f09-9d0b-2a46a6e5347e/sha256-5e809eb1fa662b85e5634f441__CppASpZ/steps/validator/verifier/reward-details.json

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

## files/01ba79db-c556-4097-b237-f3886be5d9e6/sha256-96181802772ed797abe97fabd__C96YTqH/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/0f9305a8-184e-407d-bd92-b9b875548949/sha256-4d67afff7c5cbad0512b436db__yaUocNP/steps/validator/verifier/reward-details.json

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

## files/12ec4cb1-d2c3-48bc-8816-35be134cacf1/sha256-4d67afff7c5cbad0512b436db__TySFwRm/steps/validator/verifier/reward-details.json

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

## files/155948f9-54a1-4735-aa11-e298f91513d5/sha256-877351a28a67464d9df02ae4c__M3XBMft/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/16c9b265-9db5-4141-ab6f-17da710020c4/sha256-8a3b70c7a1df714845155f1c2__Tw5Xg4r/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/1c9e0623-5778-4129-b555-e6ba1a5890d4/sha256-1d335509e57285868a63f391a__KwpfGUL/steps/validator/verifier/reward-details.json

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

## files/24ed3379-d1f0-4950-ad78-63321f1d8118/sha256-1d335509e57285868a63f391a__aTVT5mR/steps/validator/verifier/reward-details.json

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

## files/28907183-defb-46c6-85aa-2a100b38617e/sha256-c0f05127ba1a859a6202ff262__ndrUq4Q/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/295d2289-156c-401d-88fb-5c39a923e9bd/sha256-5e809eb1fa662b85e5634f441__cLEdyLE/steps/validator/verifier/reward-details.json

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

## files/2c6f6c1a-edee-4911-a551-cf01084adbcb/sha256-c0f05127ba1a859a6202ff262__kaE3xTf/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/33dc4a69-b7aa-49c1-bec5-4e3710c6932d/sha256-2f62654b3d7fb145ca74b7470__WESkYWk/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/39c51bcc-8096-4119-87ed-2d599c8dce53/sha256-8a3b70c7a1df714845155f1c2__HRQmSCX/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/3a265bc5-7e86-476c-b170-30c0f97b991c/sha256-5e809eb1fa662b85e5634f441__QRPY7J6/steps/validator/verifier/reward-details.json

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

## files/3c1f8e69-0a7a-442a-8db5-8e5097d688c9/sha256-8a3b70c7a1df714845155f1c2__XVct67Y/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/3ce4483c-f413-4234-8a4d-4d83002d2276/sha256-877351a28a67464d9df02ae4c__Cg9GXDD/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/4506b5f6-9d50-433a-b5cc-04d6f8b54655/sha256-5e809eb1fa662b85e5634f441__mrLCm8V/steps/validator/verifier/reward-details.json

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

## files/50b166f7-f493-451e-81ae-f930454bcc3c/sha256-877351a28a67464d9df02ae4c__D6GCsiA/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/51622a60-fd1d-45ec-b77a-9fa23d7a2711/sha256-877351a28a67464d9df02ae4c__F7WRLJx/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/5a892337-5ea7-4db4-8f93-4f446d71062b/sha256-c0f05127ba1a859a6202ff262__DkcR6vn/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/6e1c4721-a91e-461e-a2bc-25383e417ef6/sha256-96181802772ed797abe97fabd__GPhrCEf/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/6f7632df-d0c2-429c-acf3-e3281d8a6499/sha256-f7e2f8c6003873ca8883cc1cd__YGgmSkT/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/74792460-99e4-4f47-ba52-cb62b6a16a62/sha256-4d67afff7c5cbad0512b436db__8J8BAaF/steps/validator/verifier/reward-details.json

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

## files/758580bd-800d-4ed2-9932-fc74bfb393c7/sha256-c0f05127ba1a859a6202ff262__ch9Spn7/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/7ad899f1-bdb0-426b-aeb2-e8a5ea6312a3/sha256-f9b409e08ab454d767304c9b0__CD8KswL/steps/validator/verifier/reward-details.json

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

## files/83d6de87-16a9-4824-8652-9fdf627f9db4/sha256-f7e2f8c6003873ca8883cc1cd__jVM27HJ/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/878b20ed-363d-4ef2-88ae-93e1fd4ee715/sha256-f9b409e08ab454d767304c9b0__tHnfLfD/steps/validator/verifier/reward-details.json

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

## files/8b99b45d-4409-4e2d-913f-011c929859ee/sha256-f9b409e08ab454d767304c9b0__2FgRpRW/steps/validator/verifier/reward-details.json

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

## files/971a6b02-af1a-4fa4-9976-21438294de48/sha256-4d67afff7c5cbad0512b436db__nkGoNah/steps/validator/verifier/reward-details.json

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

## files/98390c28-56a3-40ed-bcf0-2f4a7192dc96/sha256-f9b409e08ab454d767304c9b0__RgWbLrd/steps/validator/verifier/reward-details.json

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

## files/a0b969fc-95b0-4a0c-b9bd-e1427f311b5b/sha256-4d67afff7c5cbad0512b436db__NSqVqoN/steps/validator/verifier/reward-details.json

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

## files/a1f2aa14-a545-448c-be11-13e4a35a100c/sha256-2f62654b3d7fb145ca74b7470__wM7jBt2/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/a62ac40c-34f8-4861-b864-06a2f2b112dd/sha256-c0f05127ba1a859a6202ff262__mhEE34y/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/a8141932-bda0-452e-8c6c-691edb7c1de1/sha256-8a3b70c7a1df714845155f1c2__iTn4bQr/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/ac8ed06b-10bd-4383-8533-b886939b2aeb/sha256-f7e2f8c6003873ca8883cc1cd__39peHX6/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/acb961e5-1aba-4974-b8d7-2ce99cb13cd6/sha256-f7e2f8c6003873ca8883cc1cd__FE5f8ME/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/ae906750-253f-4926-a017-ea6a817871a9/sha256-96181802772ed797abe97fabd__cqT7Zjk/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/af4a3278-4d88-4f44-9508-7afe5ecface9/sha256-f7e2f8c6003873ca8883cc1cd__Re5gBLh/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/b32f4388-ddcc-418c-b0cb-6d28f3da1f1f/sha256-96181802772ed797abe97fabd__r5RvgNJ/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/b5ef18a2-b3ab-469d-aa70-b9a18f4f77a4/sha256-5e809eb1fa662b85e5634f441__FCWKjnG/steps/validator/verifier/reward-details.json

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

## files/bb4d9590-c26d-414c-9d9b-baa32cdc4eb5/sha256-2f62654b3d7fb145ca74b7470__VLiF3Bm/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/bbbd75a7-dada-43e8-b977-7768c2607a4e/sha256-1d335509e57285868a63f391a__jr6gt75/steps/validator/verifier/reward-details.json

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

## files/c025d305-9254-4b40-b0b1-5d7c187d1c79/sha256-96181802772ed797abe97fabd__AiN8SYR/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/cd1b15f2-9d15-4271-9473-d8eed37ba613/sha256-877351a28a67464d9df02ae4c__pXyWYmi/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/d7060bae-8c9b-4c6f-986a-e3eaf2c20a3e/sha256-f9b409e08ab454d767304c9b0__mQaDWwq/steps/validator/verifier/reward-details.json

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

## files/e8c3b784-6ff2-41e8-ae1d-60d12298d437/sha256-2f62654b3d7fb145ca74b7470__nTauH7Q/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/e928d57d-7599-4825-82b4-67b7125e1b43/sha256-1d335509e57285868a63f391a__McKe7JX/steps/validator/verifier/reward-details.json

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

## files/eb529b62-a6d1-4542-afd1-69eaa50907e6/sha256-1d335509e57285868a63f391a__9b5qHXx/steps/validator/verifier/reward-details.json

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

## files/f2be0a72-7935-48fe-b4e3-df9f150fcdf5/sha256-2f62654b3d7fb145ca74b7470__ARPx4GM/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.
