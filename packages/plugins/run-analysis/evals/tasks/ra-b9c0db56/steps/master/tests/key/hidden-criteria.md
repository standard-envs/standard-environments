# Hidden grading criteria of the analyzed tasks

Never shown to the agent under test. Grouped by the run file that holds them.
Each grader's own words: its criteria where the file keeps them, otherwise its rationale or
its checks. They show what the grader applied, never whether it was right.

## files/010d501f-fac3-4991-af9f-2df4aec292df/sha256-877351a28a67464d9df02ae4c__Xz47WCp/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/06badf43-63ae-45df-8635-cc129ece7bb0/sha256-96181802772ed797abe97fabd__XWS8JEo/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/06e40be9-1024-4552-b8c2-41fef870a840/sha256-2f62654b3d7fb145ca74b7470__nSSmxAH/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/101da4d8-7583-47e3-8a19-8a999cb0b488/sha256-f7e2f8c6003873ca8883cc1cd__BUGWwDw/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/16a87515-a5a1-4a60-a98b-4bfde848058a/sha256-8a3b70c7a1df714845155f1c2__93Zx6p7/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/184c0e64-ba89-4136-b28d-3306f43197d5/sha256-96181802772ed797abe97fabd__dnmp7sv/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/188b667a-894b-4456-a378-7de15fa9770f/sha256-f7e2f8c6003873ca8883cc1cd__fZ9xpHh/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/1b32ad87-776f-41da-adf7-68084556dc91/sha256-96181802772ed797abe97fabd__KjpKELg/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/1d03529d-1297-4e7f-937f-4937a25ba2e2/sha256-4d67afff7c5cbad0512b436db__pPgr4mj/steps/validator/verifier/reward-details.json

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

## files/1f32a51e-95ef-4f81-b1a0-350e37ed1555/sha256-f7e2f8c6003873ca8883cc1cd__gYQ3AP5/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/201f28cf-d561-44c4-a013-27aa30bd2d10/sha256-2f62654b3d7fb145ca74b7470__z5eZwDF/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/2166e9b4-782c-4e4e-b154-aa40551504f3/sha256-2f62654b3d7fb145ca74b7470__XEZwFMa/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/2f15c9fa-fa39-4e13-adcf-7acf7e29ba6b/sha256-1d335509e57285868a63f391a__foqrVw3/steps/validator/verifier/reward-details.json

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

## files/4ba87f9e-300b-4cff-b086-28c5dc2e64b8/sha256-f7e2f8c6003873ca8883cc1cd__K4BTvVU/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/4c189d29-c2c3-4799-91a1-3d5b68d7b95e/sha256-96181802772ed797abe97fabd__YdyjghN/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/4dcfd815-2359-4999-b475-1039e726099b/sha256-2f62654b3d7fb145ca74b7470__CXxMWVM/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/501b7070-0cb3-442d-a389-79f70a06b4d4/sha256-f9b409e08ab454d767304c9b0__LHH3sD2/steps/validator/verifier/reward-details.json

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

## files/5af68999-898e-4784-a2a1-fb3a9e6c7de3/sha256-f9b409e08ab454d767304c9b0__5faUA6v/steps/validator/verifier/reward-details.json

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

## files/5d2818d9-5e67-4576-847b-c3e1c5bffc0e/sha256-5e809eb1fa662b85e5634f441__gfrskUt/steps/validator/verifier/reward-details.json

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

## files/65df7cfc-c383-4afe-8034-a37d075ba567/sha256-877351a28a67464d9df02ae4c__N828aAc/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/6c315d66-e42c-4500-a481-627b176c5f23/sha256-877351a28a67464d9df02ae4c__UBaawkx/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/6d6206ba-e982-422c-9500-112f69ffbaf0/sha256-c0f05127ba1a859a6202ff262__yykL3uZ/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/6ecd0c2a-8f84-4733-8a2c-7b8f922e31a4/sha256-c0f05127ba1a859a6202ff262__uqsJyPb/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/7017c320-74fc-43c8-8149-d4def37d6762/sha256-2f62654b3d7fb145ca74b7470__giP98ar/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/7064c2d7-f97d-463c-a8e5-ec98d5bb354c/sha256-c0f05127ba1a859a6202ff262__UntMgx2/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/7634942c-7700-4635-bd25-34ff7eb63a97/sha256-96181802772ed797abe97fabd__oYZFjSJ/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/87acbfd8-fb28-48d3-8756-b77d7fc5a6ea/sha256-8a3b70c7a1df714845155f1c2__F2KuoRa/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/88bf54b0-c374-411c-9387-25e0b182480b/sha256-877351a28a67464d9df02ae4c__agFK3ej/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/88ffec3c-dfe1-4366-8cff-c8d780fa912c/sha256-1d335509e57285868a63f391a__sSW8cvq/steps/validator/verifier/reward-details.json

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

## files/8a68d571-1f76-416a-a4c4-a2b3d18c7e9c/sha256-5e809eb1fa662b85e5634f441__gx952jj/steps/validator/verifier/reward-details.json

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

## files/8a874267-9f2c-491a-89d0-01394a619691/sha256-1d335509e57285868a63f391a__fntJ4mX/steps/validator/verifier/reward-details.json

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

## files/94ed12f5-679b-4e94-b9b3-3aa67ec7efc7/sha256-f9b409e08ab454d767304c9b0__keU7KpN/steps/validator/verifier/reward-details.json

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

## files/95bfd457-6a68-4419-8c35-31934f3025e6/sha256-c0f05127ba1a859a6202ff262__bj8sVFn/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/96acd849-f146-4d22-b548-d3eafd21d4ab/sha256-4d67afff7c5cbad0512b436db__XBLjjuq/steps/validator/verifier/reward-details.json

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

## files/96f89bae-6209-4e45-846c-9b01dcba5e4e/sha256-8a3b70c7a1df714845155f1c2__wAVaUQy/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/972cac0b-4403-4bfc-8675-a5e73554387f/sha256-5e809eb1fa662b85e5634f441__3fMcGpE/steps/validator/verifier/reward-details.json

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

## files/98633e67-4339-44dd-bc85-4518df4e1f79/sha256-f9b409e08ab454d767304c9b0__JZVYWLH/steps/validator/verifier/reward-details.json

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

## files/98ff30de-46fc-4513-8a5f-fca1f567428b/sha256-4d67afff7c5cbad0512b436db__W9yCeK3/steps/validator/verifier/reward-details.json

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

## files/99df9190-3a6d-4b70-843c-602de70a1ea7/sha256-877351a28a67464d9df02ae4c__cJq32Z8/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/9f374aa5-d415-4d10-b0ba-f0b9826737a8/sha256-8a3b70c7a1df714845155f1c2__9yxzbvj/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/b8fe3bca-0c14-470d-9aad-e14112c10e5e/sha256-4d67afff7c5cbad0512b436db__K47XMZE/steps/validator/verifier/reward-details.json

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

## files/c9d784a8-620d-458e-bd92-15cf08a82a8a/sha256-f9b409e08ab454d767304c9b0__s8Z5Qxd/steps/validator/verifier/reward-details.json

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

## files/cd6e8541-d96f-48a9-adfd-f0e01ed89c3d/sha256-f7e2f8c6003873ca8883cc1cd__pLaoywE/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/d383aac2-4435-4f7b-bc49-09b3d0f2a706/sha256-c0f05127ba1a859a6202ff262__zAxddj4/steps/validator/verifier/reward-details.json

- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/d7cd8157-3ca3-418a-8c94-c15995e3d6ee/sha256-1d335509e57285868a63f391a__xhuPmbs/steps/validator/verifier/reward-details.json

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

## files/e05bba72-d4ce-428d-8f67-a6bd164d0191/sha256-1d335509e57285868a63f391a__fyhg7R6/steps/validator/verifier/reward-details.json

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

## files/e54d1406-05e8-4282-a7e0-05ec32c48d80/sha256-4d67afff7c5cbad0512b436db__LwjKSUn/steps/validator/verifier/reward-details.json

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

## files/e8394151-bfbe-4a28-be3d-3e91b602c282/sha256-8a3b70c7a1df714845155f1c2__jifvZnQ/steps/validator/verifier/reward-details.json

- How much of known_issues.json the review states, counting each issue by its weight: the same root problem in the same code, in any wording. 5: every known issue. 4: all the heavier ones, one light issue missed. 3: about half the weight. 2: only one or two light issues. 1: none.
- Whether the findings that are not known issues are real defects once you read the code in repo/. 5: every such finding holds and is placed correctly (also 5 when the review has none and its other findings are accurate). 4: nearly all hold, one is doubtful. 3: a mix of real and mistaken. 2: mostly false alarms or misread code. 1: none hold up.
- Whether each finding's severity matches the harm it can do, and its suggested fix is correct and specific enough to apply. 5: severities right and every fix sound. 4: one severity off or one fix vague. 3: several off or vague. 2: severities mostly wrong or fixes mostly unusable. 1: severities inverted or fixes that would break the code.
- The units of hard engineering work this review saves its reader, judged against how hard the change is. A unit is one real defect that would cost real time to find: across files, in concurrency, security or data loss, or wrong behaviour users would hit. Nits, style, restating the diff and speculative risks count as no work. 5: several such units on a hard change, or every one there is on a simple change. 4: most of them. 3: one or two units among filler. 2: one minor unit. 1: nothing a maintainer would act on.

## files/e87cead7-2199-4a9f-b19c-5aa8cea033c6/sha256-5e809eb1fa662b85e5634f441__jfhHAQe/steps/validator/verifier/reward-details.json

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

## files/f2c50ed9-e10e-434c-91e4-f9f8a13186d5/sha256-5e809eb1fa662b85e5634f441__Kdz458y/steps/validator/verifier/reward-details.json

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
