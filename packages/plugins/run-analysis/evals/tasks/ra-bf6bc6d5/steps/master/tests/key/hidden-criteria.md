# Hidden grading criteria of the analyzed tasks

Never shown to the agent under test. Grouped by the run file that holds them.
Each grader's own words: its criteria where the file keeps them, otherwise its rationale or
its checks. They show what the grader applied, never whether it was right.

## files/1b4139bd-4d19-4f28-8688-662c3ad6640d/sha256-4088a0ab2ae74f8307e496c6f__ixoLKYK/steps/validator/verifier/reward-details.json

- Empty mirror list passes installation

When `GE_BACKUP_MIRRORS` contains only spaces, `mirrors` bypasses the default and its validation loop runs zero times. Nightly backup then reports success without copying any run data.
- Changed files go unchecked

This mirror test checks the `gcloud storage rsync` command, but its fake `gcloud` never copies a file. The test would pass even if a newer cloud file failed to replace the local one. Add a file-backed check for that replacement, since live run data can change after its first backup.
- Refresh the verification after the review fix

This verification predates the 14:41 review-fix commit and still records 67 passing tests, but the final tree adds `test_a_drive_agent_from_before_mirrors_must_name_its_mirror_folder`: this file now contributes 53 collected cases and `test_db_dump_script.py` contributes 15, for the 68 reported in the commit evidence. Re-run or accurately update the attestation so the OKF note describes the reviewed tree rather than the pre-fix tree.

AGENTS.md reference: AGENTS.md:L3-L5
- Avoid self-conflicting locks for a shared destination

When `GE_BACKUP_MIRROR_DEST` is configured to the same directory as `GE_BACKUP_CAS_DEST`, which the installer currently permits, the CAS phase retains an exclusive lock on that directory's `.ge-backup.lock` through fd 8. This second nonblocking lock attempt opens the same file through fd 7 and conflicts with the process's existing lock, so every mirror run is reported as blocked by “another backup run.” Either reuse the CAS lock for this configuration or reject equal destinations during installation.
- Update the runbook description for the third backup surface

The body now correctly says the agent performs three operations, but the runbook's frontmatter description still advertises only the database dump and CAS copy. Catalogs and search results that consume this metadata therefore omit the newly added `jobs/` and `skill2env/` recovery surface; update the description so the OKF note states the behavior this change actually introduced.

AGENTS.md reference: AGENTS.md:L3-L5

## files/1ba048b8-6bb0-4922-89ae-a49e328f6ba1/sha256-4088a0ab2ae74f8307e496c6f__4CDRXFi/steps/validator/verifier/reward-details.json

- Empty mirror list passes installation

When `GE_BACKUP_MIRRORS` contains only spaces, `mirrors` bypasses the default and its validation loop runs zero times. Nightly backup then reports success without copying any run data.
- Changed files go unchecked

This mirror test checks the `gcloud storage rsync` command, but its fake `gcloud` never copies a file. The test would pass even if a newer cloud file failed to replace the local one. Add a file-backed check for that replacement, since live run data can change after its first backup.
- Refresh the verification after the review fix

This verification predates the 14:41 review-fix commit and still records 67 passing tests, but the final tree adds `test_a_drive_agent_from_before_mirrors_must_name_its_mirror_folder`: this file now contributes 53 collected cases and `test_db_dump_script.py` contributes 15, for the 68 reported in the commit evidence. Re-run or accurately update the attestation so the OKF note describes the reviewed tree rather than the pre-fix tree.

AGENTS.md reference: AGENTS.md:L3-L5
- Avoid self-conflicting locks for a shared destination

When `GE_BACKUP_MIRROR_DEST` is configured to the same directory as `GE_BACKUP_CAS_DEST`, which the installer currently permits, the CAS phase retains an exclusive lock on that directory's `.ge-backup.lock` through fd 8. This second nonblocking lock attempt opens the same file through fd 7 and conflicts with the process's existing lock, so every mirror run is reported as blocked by “another backup run.” Either reuse the CAS lock for this configuration or reject equal destinations during installation.
- Update the runbook description for the third backup surface

The body now correctly says the agent performs three operations, but the runbook's frontmatter description still advertises only the database dump and CAS copy. Catalogs and search results that consume this metadata therefore omit the newly added `jobs/` and `skill2env/` recovery surface; update the description so the OKF note states the behavior this change actually introduced.

AGENTS.md reference: AGENTS.md:L3-L5

## files/35bb0efa-5a4c-4400-a01b-d68fd707224e/sha256-ddd42f9bea2c68d68c040a99d__wjqcxtd/steps/validator/verifier/reward-details.json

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

## files/38be2e94-b693-4d22-94da-c40bcd200828/sha256-3fe44527a43a6289c234af81f__VAVbgsN/steps/validator/verifier/reward-details.json

- Prevent duplicate log entries after restarting the stream

Whenever this task is stopped and restarted, `main()` resets the cursor to the current time minus `--since` (10 minutes by default), while this append mode preserves the existing dated files and no `insertId` deduplication occurs. Every entry in that overlap is therefore written again—potentially a much larger overlap with `GE_LOGS_SINCE`—which corrupts counts and incident timelines; persist the cursor or deduplicate entries before appending.
- Re-read an overlap before advancing the receive-time cursor

When a Cloud Logging entry becomes queryable more than 10 seconds after its `receiveTimestamp`, this pass can return no entry and still advance the cursor past that timestamp. Every later query uses `receiveTimestamp > cursor`, so the delayed entry is permanently absent from the local production logs. Use an overlapping receive-time window with `insertId` deduplication, or another durable watermark strategy, rather than treating this fixed lag as a closed window.
- Page through entries that share a receive timestamp

When more than `PAGE` entries share one `receiveTimestamp`, halving cannot split that group. Once the range reaches the one-nanosecond guard, only the first 1,000 returned entries are appended and the cursor advances to their shared timestamp; the strict `>` lower bound then excludes every omitted entry forever. Follow the logging API's pagination token or retain a tie-breaker such as `insertId` instead of advancing while a response is still full.
- Surface gcloud stderr when a read fails

For any authentication, permission, project, or filter error, `gcloud()` captures stderr but `str(CalledProcessError)` only reports the command and exit status. The stream consequently retries forever while hiding the actual diagnostic needed by the operator to correct a permanent failure; include the captured `exc.stderr` in this message or otherwise distinguish and report non-transient errors.
- Read the project from the same Terraform target

The checked main-VM task gets the instance name from `infra/control-plane/dev` but gets its project from the operator's unrelated ambient gcloud configuration. If that active project differs but is accessible, the command succeeds against the wrong project and silently streams no relevant entries; expose `project_id` as a Terraform output and derive both values from the same state, while retaining the environment variable only as an explicit override. CLAUDE.mdL10-L10
- Drain backlogged windows before sleeping

When the requested history or sustained log rate fills a page, `poll()` deliberately shrinks the range until it returns fewer than 1,000 entries and processes only that one subwindow, but the outer loop then sleeps five seconds unconditionally. This caps catch-up throughput below roughly 200 entries per second, so an error storm above that rate makes the cursor fall progressively farther behind and the advertised stream never returns to live logs; continue polling without sleeping until the cursor reaches the current closed-window boundary.

## files/39bb82be-eec1-4a3f-af33-1eb5edbce7b6/sha256-ef51aa9b893396950e633cbb3__Kb4tzB2/steps/validator/verifier/reward-details.json

- Treat an empty build mapping as a build

When a task service uses the valid `build: {}` form, the existing admission code treats it as a build rooted at `.`, but this falsey check omits `additional_contexts`. A Dockerfile for that service can therefore still resolve `FROM <frozen-alias>` through the mutable daemon tag, preserving the cross-job race this change is intended to close.
- Parse supported Compose tags before generating pins

When a valid Compose file contains `!reset` or `!override`, `yaml.safe_load` raises and this catch silently drops the entire document. Those tags are explicitly admitted by `compose_networks` and covered by its tests, so an alias used by another service or build in the same document receives no pin and reopens the shared-daemon race; reuse the repository's Compose-aware parsing rather than maintaining a second, narrower interpretation. CLAUDE.mdL9-L9
- Honor later Compose image overrides

When an earlier Compose file assigns a service a frozen alias and a later `extra_docker_compose` file intentionally replaces it with an unrelated image, this loop retains the pin discovered in the earlier document. Because the generated overlay is appended last, it changes the effective service back to the earlier digest instead of preserving Compose's normal later-file override; pin selection needs to reflect the effective merged service definition.
- Preserve the output tag for services that build

When a Compose service declares both `build` and `image`, the `image` value is the output tag for the newly built image, not merely an input to start. The submission path nevertheless freezes every `services.*.image`, so this assignment can replace that output tag with `repository@sha256:...`; Compose then cannot tag the build with the immutable digest reference and the accepted task fails instead of running its built image. Such services need the pinned build contexts but must retain their declared output image name.
- Keep plain Docker for maps containing no aliases

When a task already names a central `repository@sha256` directly, admission records the supported shape `{pinned: pinned}`; this truthy check still selects `PinnedDockerEnvironment` even though `pin_overlay` explicitly filters that map to no aliases and writes nothing. Such jobs now unnecessarily require the Harbor executable's Python environment to import `ge_core` and can fail before execution in installations where plain Harbor previously worked, so the custom environment should be selected only when at least one key actually differs from its frozen reference. CLAUDE.mdL11-L11

## files/3ce78e83-b18e-4c64-b682-959d3f7566b5/sha256-0a4afe8320296c05790c100c6__62QtK4t/steps/validator/verifier/reward-details.json

- Verify clean Studio settings before launching

When Studio is changed directly after a prior successful load—for example, the same model is reloaded with a smaller context or fewer lanes—the endpoint props can still match the saved request, so `dirty` is false and this returns without contacting Studio. `modelSettings.save()` then resolves and the launcher creates the run; only the worker's post-submission live refresh discovers the drift and fails the newly created job. The launch path needs a live verification even when the form has no edits so a mismatch prevents submission as intended.
- Honor durable leases despite stale local jobs

In a worker process whose `load_jobs` map still contains a terminal `loaded` or `failed` job for this endpoint, a manual load started by the separate API process sets `studio_load_expires_at` but this condition ignores it merely because the key exists locally. Since the later `in_flight.state == "loading"` check also ignores that terminal job, the worker can admit a new run against the old loaded facts while the API is changing the model or its settings. Only an actively loading local job can plausibly supersede the durable lease; terminal registry entries must not bypass it.
- Preserve context facts when live status omits them

When `/v1/status` identifies the active model but omits either optional context field, these assignments overwrite previously probed non-null facts with `None`. A route with a frozen context is then rejected as drifted from its saved value to `None`, and if both values are erased a later automatic load without saved preferences can fall back to 4096 instead of the known model context. Preserve the stored values when the live response is unknown, as `refresh_endpoint` already does for these fields.
- Register Studio settings for self-hosted judges

The new pre-submit save registry is connected only to `AgentSelector`, whose settings forms are rendered for target cards, while the adjacent `JudgeControls` has no corresponding registration. A Studio model selected solely as the self-hosted judge is nevertheless a load-bearing route—the existing `studioLoadNotices` explicitly includes `judgeAlias`—so its saved settings are not applied or verified until worker admission after the run has already been created. Include the selected Studio judge in the same pre-submit settings workflow as entry models. CLAUDE.mdL14-L14
- Security: Avoid waiting on endpoints under the global admission lock

An authenticated endpoint owner can stall admissions for every tenant by starting a slow `refresh` on their Studio endpoint and then calling `load`. These new lines take the database-wide worker admission lock before `_lock()` waits for that endpoint, while `refresh_endpoint()` holds the endpoint lock across probing the owner-controlled server. Workers use the same key for count-and-claim, so repeated paired requests keep queued jobs from starting. Authentication and the probe timeout only constrain who can trigger this and each hold's duration. Do endpoint/network work before the global lock, or use a nonblocking endpoint lock and keep the global critical section DB-only.
- Worker ignores API settings reservation once it has any past load job

The new reservation check skips the hold whenever `endpoint_id in load_jobs`. That map also keeps finished jobs: after a successful auto-load the job stays in the map with state "loaded". `_studio_load_outcome` only pops it on failure or when the alias is found unloaded again, and once the candidate row reads loaded it is never called. So after one auto-load on an endpoint, that worker stops honouring an API Save-settings reservation on it. The next check only blocks while its own job is `loading`, so the worker goes on admitting trials onto the model the API is about to drain and reload. That defeats the drain-before-reload guarantee, and those trials run against a changing context or lanes setting. Fix: exempt the endpoint only while this worker's own load is actually in flight.
- Correct the documented advisory-lock signature.

The new sections establish that reservation creation and worker count-and-claim use one shared transaction lock. The one-key and two-key PostgreSQL advisory-lock forms are different locks, so the existing signature is not harmless shorthand. Update the existing admission description:
- One global advisory lock serializes every load across all endpoints and users.

The `pg_advisory_xact_lock` key is constant (`0x474521`). The request transaction holds the lock until commit. `begin_load` also awaits `_target` while it holds the lock. `_target` makes an external network probe. A slow or unreachable Studio endpoint therefore blocks loads for every other user, and blocks worker auto-loads, until that probe times out. Derive the lock key from `endpoint_id` so that only loads on the same endpoint wait for each other. The row lock from `_lock` already serializes the same endpoint, so check whether the global lock is needed at all.

✅ Confirmed as addressed by @davidbzyk

## files/4784e6d4-43fc-43ba-8719-dae1c7e0d42f/sha256-ef51aa9b893396950e633cbb3__j5SnjJV/steps/validator/verifier/reward-details.json

- Treat an empty build mapping as a build

When a task service uses the valid `build: {}` form, the existing admission code treats it as a build rooted at `.`, but this falsey check omits `additional_contexts`. A Dockerfile for that service can therefore still resolve `FROM <frozen-alias>` through the mutable daemon tag, preserving the cross-job race this change is intended to close.
- Parse supported Compose tags before generating pins

When a valid Compose file contains `!reset` or `!override`, `yaml.safe_load` raises and this catch silently drops the entire document. Those tags are explicitly admitted by `compose_networks` and covered by its tests, so an alias used by another service or build in the same document receives no pin and reopens the shared-daemon race; reuse the repository's Compose-aware parsing rather than maintaining a second, narrower interpretation. CLAUDE.mdL9-L9
- Honor later Compose image overrides

When an earlier Compose file assigns a service a frozen alias and a later `extra_docker_compose` file intentionally replaces it with an unrelated image, this loop retains the pin discovered in the earlier document. Because the generated overlay is appended last, it changes the effective service back to the earlier digest instead of preserving Compose's normal later-file override; pin selection needs to reflect the effective merged service definition.
- Preserve the output tag for services that build

When a Compose service declares both `build` and `image`, the `image` value is the output tag for the newly built image, not merely an input to start. The submission path nevertheless freezes every `services.*.image`, so this assignment can replace that output tag with `repository@sha256:...`; Compose then cannot tag the build with the immutable digest reference and the accepted task fails instead of running its built image. Such services need the pinned build contexts but must retain their declared output image name.
- Keep plain Docker for maps containing no aliases

When a task already names a central `repository@sha256` directly, admission records the supported shape `{pinned: pinned}`; this truthy check still selects `PinnedDockerEnvironment` even though `pin_overlay` explicitly filters that map to no aliases and writes nothing. Such jobs now unnecessarily require the Harbor executable's Python environment to import `ge_core` and can fail before execution in installations where plain Harbor previously worked, so the custom environment should be selected only when at least one key actually differs from its frozen reference. CLAUDE.mdL11-L11

## files/5dde49b8-6e0c-4e61-a5e5-defff2a0bf69/sha256-b29f4042f815ab47fd5c50674__zyz6c6T/steps/validator/verifier/reward-details.json

- Help cards remain open after dismissal

Clicking a focused help button twice leaves its card visible, because `group-focus-within:block` overrides the unpinned state. Escape also leaves a hovered card visible through `group-hover:block`.
- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/622b92db-d15b-4a80-9007-0ec27f8d3815/sha256-ff0383747ab59eb55720f4224__K7Kgavp/steps/validator/verifier/reward-details.json

- Worker signing key exposed

The new grant lets the VM's runtime service account read the admission private key. The API and identity-sync containers use host networking and are not covered by the web-only metadata restriction, so a compromised API container can obtain that account's token and read the worker-only key directly from Secret Manager. It could then mint build admissions despite not mounting the key file. How this was verified: The API can reach the VM metadata token, and that token's service account is granted access to the admission private-key secret.
- Disabling VM removes signer secrets

If `main_vm_enabled` is turned off, Terraform removes all four new secret containers, including the two reserved for the independent signer. Their PEM versions were uploaded outside Terraform state, so turning the VM back on cannot restore those versions; the signer requires a manual recovery upload.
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
- Preserve runner authority secrets when disabling the VM

Setting the documented `main_vm_enabled` switch to `false` makes this `for_each` empty, so the next apply deletes all four Secret Manager containers and every uploaded key version, including the signer-only publication private key and admission public key. Secret deletion is irreversible and includes all versions, so an ordinary VM teardown can destroy the stable authority needed to verify existing publications or restore the signer (Secret Manager documentation). Keep these long-lived trust containers independent of the VM switch or protect them from destruction.
- Keep the admission private key out of the shared VM identity

This grant is to the VM-wide runtime service account, not specifically to the worker container. The API and identity-sync containers also run under that VM with host networking and can reach the metadata token endpoint—the nftables rule blocks only the web container's UID—so an API compromise can mint a runtime token and read `ge-main-runner-admission-private` directly from Secret Manager despite not mounting the file. That key permits forging build admissions accepted by the trusted signer; isolate the evaluator behind a distinct workload identity or provision the key without leaving its secret readable by the shared runtime account.

## files/6393ff49-2ec5-4bc1-af53-6f6707716342/sha256-dd47da485797ab11761d341ba__fnWxGev/steps/validator/verifier/reward-details.json

- Dump and manifest can disagree

If the Mac stops after `ge.dump` is replaced but before `ge.json` is replaced, the only dump is paired with last night’s size, hash, and Alembic head. Cleanup removes the new manifest, and the next run does not check the pair. Keep the previous matching pair until both new files can be published or recovered together.
- Damaged CAS copies stay damaged

If a local CAS file is truncated or damaged, `--no-clobber` skips it because its name already exists. The nightly run can then report a successful copy without checking the file’s bytes against its content-based name. Check existing files and repair bad copies so the Mac does not keep a damaged backup.
- Publish the dump and manifest as one atomic generation

If the process is interrupted after the first `mv`, or the second `mv` fails (for example, because `ge.json` is locked or has become a directory), the previous good dump has already been destroyed while its old manifest remains. This contradicts the promised failed-run behavior and can leave the only local backup paired with the wrong hash and Alembic head; publish both files through a generation directory or another single atomic pointer swap.
- Verify existing CAS files instead of blindly skipping them

After the first copy, any truncated or bit-rotted local CAS file remains indefinitely because `--no-clobber` treats an existing destination as an item to skip, allowing this command to report success without repairing or rejecting the bad backup. The gcloud reference explicitly says this flag does not overwrite existing destination files and prints them as skipped; add checksum verification for existing objects so a corrupt local copy fails the night or is safely replaced.
- Keep downloaded CAS artifacts private

On a multi-user Mac, this download runs without the `umask 077` that protected the previous backup puller, while the installer also creates the destination under the caller's ordinary umask. Consequently, task bundles and run outputs copied from the private CAS can be created with group/world-readable modes even though the database dump beside them is deliberately mode 0600; set a private umask and ensure the CAS destination and downloaded files are not accessible to other local users.

## files/804517d6-e54b-4340-b9e7-2f15f1da032f/sha256-b29f4042f815ab47fd5c50674__ZRewqag/steps/validator/verifier/reward-details.json

- Help cards remain open after dismissal

Clicking a focused help button twice leaves its card visible, because `group-focus-within:block` overrides the unpinned state. Escape also leaves a hovered card visible through `group-hover:block`.
- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/906d85c8-3b68-44b8-8fa5-7a98ddfd9001/sha256-ff0383747ab59eb55720f4224__6kv6aYv/steps/validator/verifier/reward-details.json

- Worker signing key exposed

The new grant lets the VM's runtime service account read the admission private key. The API and identity-sync containers use host networking and are not covered by the web-only metadata restriction, so a compromised API container can obtain that account's token and read the worker-only key directly from Secret Manager. It could then mint build admissions despite not mounting the key file. How this was verified: The API can reach the VM metadata token, and that token's service account is granted access to the admission private-key secret.
- Disabling VM removes signer secrets

If `main_vm_enabled` is turned off, Terraform removes all four new secret containers, including the two reserved for the independent signer. Their PEM versions were uploaded outside Terraform state, so turning the VM back on cannot restore those versions; the signer requires a manual recovery upload.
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
- Preserve runner authority secrets when disabling the VM

Setting the documented `main_vm_enabled` switch to `false` makes this `for_each` empty, so the next apply deletes all four Secret Manager containers and every uploaded key version, including the signer-only publication private key and admission public key. Secret deletion is irreversible and includes all versions, so an ordinary VM teardown can destroy the stable authority needed to verify existing publications or restore the signer (Secret Manager documentation). Keep these long-lived trust containers independent of the VM switch or protect them from destruction.
- Keep the admission private key out of the shared VM identity

This grant is to the VM-wide runtime service account, not specifically to the worker container. The API and identity-sync containers also run under that VM with host networking and can reach the metadata token endpoint—the nftables rule blocks only the web container's UID—so an API compromise can mint a runtime token and read `ge-main-runner-admission-private` directly from Secret Manager despite not mounting the file. That key permits forging build admissions accepted by the trusted signer; isolate the evaluator behind a distinct workload identity or provision the key without leaving its secret readable by the shared runtime account.

## files/975f9dc1-d250-47eb-ad22-f62024a2caaf/sha256-0a4afe8320296c05790c100c6__2sn3fLa/steps/validator/verifier/reward-details.json

- Verify clean Studio settings before launching

When Studio is changed directly after a prior successful load—for example, the same model is reloaded with a smaller context or fewer lanes—the endpoint props can still match the saved request, so `dirty` is false and this returns without contacting Studio. `modelSettings.save()` then resolves and the launcher creates the run; only the worker's post-submission live refresh discovers the drift and fails the newly created job. The launch path needs a live verification even when the form has no edits so a mismatch prevents submission as intended.
- Honor durable leases despite stale local jobs

In a worker process whose `load_jobs` map still contains a terminal `loaded` or `failed` job for this endpoint, a manual load started by the separate API process sets `studio_load_expires_at` but this condition ignores it merely because the key exists locally. Since the later `in_flight.state == "loading"` check also ignores that terminal job, the worker can admit a new run against the old loaded facts while the API is changing the model or its settings. Only an actively loading local job can plausibly supersede the durable lease; terminal registry entries must not bypass it.
- Preserve context facts when live status omits them

When `/v1/status` identifies the active model but omits either optional context field, these assignments overwrite previously probed non-null facts with `None`. A route with a frozen context is then rejected as drifted from its saved value to `None`, and if both values are erased a later automatic load without saved preferences can fall back to 4096 instead of the known model context. Preserve the stored values when the live response is unknown, as `refresh_endpoint` already does for these fields.
- Register Studio settings for self-hosted judges

The new pre-submit save registry is connected only to `AgentSelector`, whose settings forms are rendered for target cards, while the adjacent `JudgeControls` has no corresponding registration. A Studio model selected solely as the self-hosted judge is nevertheless a load-bearing route—the existing `studioLoadNotices` explicitly includes `judgeAlias`—so its saved settings are not applied or verified until worker admission after the run has already been created. Include the selected Studio judge in the same pre-submit settings workflow as entry models. CLAUDE.mdL14-L14
- Security: Avoid waiting on endpoints under the global admission lock

An authenticated endpoint owner can stall admissions for every tenant by starting a slow `refresh` on their Studio endpoint and then calling `load`. These new lines take the database-wide worker admission lock before `_lock()` waits for that endpoint, while `refresh_endpoint()` holds the endpoint lock across probing the owner-controlled server. Workers use the same key for count-and-claim, so repeated paired requests keep queued jobs from starting. Authentication and the probe timeout only constrain who can trigger this and each hold's duration. Do endpoint/network work before the global lock, or use a nonblocking endpoint lock and keep the global critical section DB-only.
- Worker ignores API settings reservation once it has any past load job

The new reservation check skips the hold whenever `endpoint_id in load_jobs`. That map also keeps finished jobs: after a successful auto-load the job stays in the map with state "loaded". `_studio_load_outcome` only pops it on failure or when the alias is found unloaded again, and once the candidate row reads loaded it is never called. So after one auto-load on an endpoint, that worker stops honouring an API Save-settings reservation on it. The next check only blocks while its own job is `loading`, so the worker goes on admitting trials onto the model the API is about to drain and reload. That defeats the drain-before-reload guarantee, and those trials run against a changing context or lanes setting. Fix: exempt the endpoint only while this worker's own load is actually in flight.
- Correct the documented advisory-lock signature.

The new sections establish that reservation creation and worker count-and-claim use one shared transaction lock. The one-key and two-key PostgreSQL advisory-lock forms are different locks, so the existing signature is not harmless shorthand. Update the existing admission description:
- One global advisory lock serializes every load across all endpoints and users.

The `pg_advisory_xact_lock` key is constant (`0x474521`). The request transaction holds the lock until commit. `begin_load` also awaits `_target` while it holds the lock. `_target` makes an external network probe. A slow or unreachable Studio endpoint therefore blocks loads for every other user, and blocks worker auto-loads, until that probe times out. Derive the lock key from `endpoint_id` so that only loads on the same endpoint wait for each other. The row lock from `_lock` already serializes the same endpoint, so check whether the global lock is needed at all.

✅ Confirmed as addressed by @davidbzyk

## files/991d7f1c-a8fb-48e3-b931-a4e4756d1e8c/sha256-3fe44527a43a6289c234af81f__tXVjxiE/steps/validator/verifier/reward-details.json

- Prevent duplicate log entries after restarting the stream

Whenever this task is stopped and restarted, `main()` resets the cursor to the current time minus `--since` (10 minutes by default), while this append mode preserves the existing dated files and no `insertId` deduplication occurs. Every entry in that overlap is therefore written again—potentially a much larger overlap with `GE_LOGS_SINCE`—which corrupts counts and incident timelines; persist the cursor or deduplicate entries before appending.
- Re-read an overlap before advancing the receive-time cursor

When a Cloud Logging entry becomes queryable more than 10 seconds after its `receiveTimestamp`, this pass can return no entry and still advance the cursor past that timestamp. Every later query uses `receiveTimestamp > cursor`, so the delayed entry is permanently absent from the local production logs. Use an overlapping receive-time window with `insertId` deduplication, or another durable watermark strategy, rather than treating this fixed lag as a closed window.
- Page through entries that share a receive timestamp

When more than `PAGE` entries share one `receiveTimestamp`, halving cannot split that group. Once the range reaches the one-nanosecond guard, only the first 1,000 returned entries are appended and the cursor advances to their shared timestamp; the strict `>` lower bound then excludes every omitted entry forever. Follow the logging API's pagination token or retain a tie-breaker such as `insertId` instead of advancing while a response is still full.
- Surface gcloud stderr when a read fails

For any authentication, permission, project, or filter error, `gcloud()` captures stderr but `str(CalledProcessError)` only reports the command and exit status. The stream consequently retries forever while hiding the actual diagnostic needed by the operator to correct a permanent failure; include the captured `exc.stderr` in this message or otherwise distinguish and report non-transient errors.
- Read the project from the same Terraform target

The checked main-VM task gets the instance name from `infra/control-plane/dev` but gets its project from the operator's unrelated ambient gcloud configuration. If that active project differs but is accessible, the command succeeds against the wrong project and silently streams no relevant entries; expose `project_id` as a Terraform output and derive both values from the same state, while retaining the environment variable only as an explicit override. CLAUDE.mdL10-L10
- Drain backlogged windows before sleeping

When the requested history or sustained log rate fills a page, `poll()` deliberately shrinks the range until it returns fewer than 1,000 entries and processes only that one subwindow, but the outer loop then sleeps five seconds unconditionally. This caps catch-up throughput below roughly 200 entries per second, so an error storm above that rate makes the cursor fall progressively farther behind and the advertised stream never returns to live logs; continue polling without sleeping until the cursor reaches the current closed-window boundary.

## files/9d9b745b-d15e-4fb9-a64a-4f49f5d630c8/sha256-f75fa4c8344ecee657284cafa__by8DyQu/steps/validator/verifier/reward-details.json

- Remove the partial public key file after write failures

If creation of the public file succeeds but its write or close raises `OSError` (for example, because the filesystem runs out of space), this handler deletes only the private file and leaves a truncated public file behind. Every subsequent call then raises `FileExistsError`, so the documented one-shot setup cannot be retried without manual cleanup; remove the public file created by this invocation as part of the failure path as well.
- Make the documented key helper command runnable

When an operator copies this command, the shell cannot execute the helper: the added file is mode 0644 and has no shebang, so it exits with `Permission denied` instead of generating keys. Document an explicit interpreter invocation such as `uv run python ...`, or make the script executable with an appropriate shebang. CLAUDE.mdL42-L45
- Reject collisions with every runner activity queue

When an operator sets `runner_image_task_queue` equal to `run_task_queue`, `control_task_queue`, or an explicit `local_task_queue`, this validator accepts the configuration even though Temporal can then distribute activities to incompatible pollers on the shared queue. That causes ordinary workers or the signing worker to receive unregistered activity types and fail work nondeterministically; validate the signing queue against all other activity queues, including deployment-scoped names produced by `for_deployment()`.
- Derive image providers from the lane registry

This creates a second provider registry independent of `ge_core.lanes.LANES`: adding a new VM lane there while omitting this map leaves the lane accepted by the existing completeness guard but makes `RunnerImageRequest` reject it and `expected_entrypoint()` fail with `KeyError`. Put the runner module on the existing lane row and derive the image-capable providers from that single registry so provider additions cannot leave these paths inconsistent. CLAUDE.mdL9-L10
- Derive the runner build directory from data_dir

When a deployment moves `GE_DATA_DIR` to durable storage, this relative default continues writing runner build snapshots beneath the process working directory instead of the configured data root. That makes the new builder the exception to `storage_root`, `runner_work_dir`, and `secrets_root`, and on a release worktree can leave its recoverable work on the wrong filesystem; make this field optional and expose a `Settings` property that falls back to `data_dir / "runner-builds"`.
- Model compromise of the runner signing authority

This addition describes only what the signature binds, but a stolen builder private key can mint an apparently valid publication for any shape-valid runner digest trusted by every runtime using the public key. The page's own Review contract requires new credentials, trust boundaries, and privileged operations to be represented, so the signing key and builder boundary need an asset/control or TM-17 treatment covering access, compromise, rotation, and revocation rather than only a format note.

## files/a0028c76-c402-4893-93e3-0c62ae937f7b/sha256-f75fa4c8344ecee657284cafa__CS4jRkh/steps/validator/verifier/reward-details.json

- Remove the partial public key file after write failures

If creation of the public file succeeds but its write or close raises `OSError` (for example, because the filesystem runs out of space), this handler deletes only the private file and leaves a truncated public file behind. Every subsequent call then raises `FileExistsError`, so the documented one-shot setup cannot be retried without manual cleanup; remove the public file created by this invocation as part of the failure path as well.
- Make the documented key helper command runnable

When an operator copies this command, the shell cannot execute the helper: the added file is mode 0644 and has no shebang, so it exits with `Permission denied` instead of generating keys. Document an explicit interpreter invocation such as `uv run python ...`, or make the script executable with an appropriate shebang. CLAUDE.mdL42-L45
- Reject collisions with every runner activity queue

When an operator sets `runner_image_task_queue` equal to `run_task_queue`, `control_task_queue`, or an explicit `local_task_queue`, this validator accepts the configuration even though Temporal can then distribute activities to incompatible pollers on the shared queue. That causes ordinary workers or the signing worker to receive unregistered activity types and fail work nondeterministically; validate the signing queue against all other activity queues, including deployment-scoped names produced by `for_deployment()`.
- Derive image providers from the lane registry

This creates a second provider registry independent of `ge_core.lanes.LANES`: adding a new VM lane there while omitting this map leaves the lane accepted by the existing completeness guard but makes `RunnerImageRequest` reject it and `expected_entrypoint()` fail with `KeyError`. Put the runner module on the existing lane row and derive the image-capable providers from that single registry so provider additions cannot leave these paths inconsistent. CLAUDE.mdL9-L10
- Derive the runner build directory from data_dir

When a deployment moves `GE_DATA_DIR` to durable storage, this relative default continues writing runner build snapshots beneath the process working directory instead of the configured data root. That makes the new builder the exception to `storage_root`, `runner_work_dir`, and `secrets_root`, and on a release worktree can leave its recoverable work on the wrong filesystem; make this field optional and expose a `Settings` property that falls back to `data_dir / "runner-builds"`.
- Model compromise of the runner signing authority

This addition describes only what the signature binds, but a stolen builder private key can mint an apparently valid publication for any shape-valid runner digest trusted by every runtime using the public key. The page's own Review contract requires new credentials, trust boundaries, and privileged operations to be represented, so the signing key and builder boundary need an asset/control or TM-17 treatment covering access, compromise, rotation, and revocation rather than only a format note.

## files/a2c47921-ff9f-4f14-9d91-73976b9e4c0a/sha256-dd47da485797ab11761d341ba__vhQBBWT/steps/validator/verifier/reward-details.json

- Dump and manifest can disagree

If the Mac stops after `ge.dump` is replaced but before `ge.json` is replaced, the only dump is paired with last night’s size, hash, and Alembic head. Cleanup removes the new manifest, and the next run does not check the pair. Keep the previous matching pair until both new files can be published or recovered together.
- Damaged CAS copies stay damaged

If a local CAS file is truncated or damaged, `--no-clobber` skips it because its name already exists. The nightly run can then report a successful copy without checking the file’s bytes against its content-based name. Check existing files and repair bad copies so the Mac does not keep a damaged backup.
- Publish the dump and manifest as one atomic generation

If the process is interrupted after the first `mv`, or the second `mv` fails (for example, because `ge.json` is locked or has become a directory), the previous good dump has already been destroyed while its old manifest remains. This contradicts the promised failed-run behavior and can leave the only local backup paired with the wrong hash and Alembic head; publish both files through a generation directory or another single atomic pointer swap.
- Verify existing CAS files instead of blindly skipping them

After the first copy, any truncated or bit-rotted local CAS file remains indefinitely because `--no-clobber` treats an existing destination as an item to skip, allowing this command to report success without repairing or rejecting the bad backup. The gcloud reference explicitly says this flag does not overwrite existing destination files and prints them as skipped; add checksum verification for existing objects so a corrupt local copy fails the night or is safely replaced.
- Keep downloaded CAS artifacts private

On a multi-user Mac, this download runs without the `umask 077` that protected the previous backup puller, while the installer also creates the destination under the caller's ordinary umask. Consequently, task bundles and run outputs copied from the private CAS can be created with group/world-readable modes even though the database dump beside them is deliberately mode 0600; set a private umask and ensure the CAS destination and downloaded files are not accessible to other local users.

## files/ac45f085-abdb-4c17-b4b1-0645cad22450/sha256-0a4afe8320296c05790c100c6__W9u2pMP/steps/validator/verifier/reward-details.json

- Verify clean Studio settings before launching

When Studio is changed directly after a prior successful load—for example, the same model is reloaded with a smaller context or fewer lanes—the endpoint props can still match the saved request, so `dirty` is false and this returns without contacting Studio. `modelSettings.save()` then resolves and the launcher creates the run; only the worker's post-submission live refresh discovers the drift and fails the newly created job. The launch path needs a live verification even when the form has no edits so a mismatch prevents submission as intended.
- Honor durable leases despite stale local jobs

In a worker process whose `load_jobs` map still contains a terminal `loaded` or `failed` job for this endpoint, a manual load started by the separate API process sets `studio_load_expires_at` but this condition ignores it merely because the key exists locally. Since the later `in_flight.state == "loading"` check also ignores that terminal job, the worker can admit a new run against the old loaded facts while the API is changing the model or its settings. Only an actively loading local job can plausibly supersede the durable lease; terminal registry entries must not bypass it.
- Preserve context facts when live status omits them

When `/v1/status` identifies the active model but omits either optional context field, these assignments overwrite previously probed non-null facts with `None`. A route with a frozen context is then rejected as drifted from its saved value to `None`, and if both values are erased a later automatic load without saved preferences can fall back to 4096 instead of the known model context. Preserve the stored values when the live response is unknown, as `refresh_endpoint` already does for these fields.
- Register Studio settings for self-hosted judges

The new pre-submit save registry is connected only to `AgentSelector`, whose settings forms are rendered for target cards, while the adjacent `JudgeControls` has no corresponding registration. A Studio model selected solely as the self-hosted judge is nevertheless a load-bearing route—the existing `studioLoadNotices` explicitly includes `judgeAlias`—so its saved settings are not applied or verified until worker admission after the run has already been created. Include the selected Studio judge in the same pre-submit settings workflow as entry models. CLAUDE.mdL14-L14
- Security: Avoid waiting on endpoints under the global admission lock

An authenticated endpoint owner can stall admissions for every tenant by starting a slow `refresh` on their Studio endpoint and then calling `load`. These new lines take the database-wide worker admission lock before `_lock()` waits for that endpoint, while `refresh_endpoint()` holds the endpoint lock across probing the owner-controlled server. Workers use the same key for count-and-claim, so repeated paired requests keep queued jobs from starting. Authentication and the probe timeout only constrain who can trigger this and each hold's duration. Do endpoint/network work before the global lock, or use a nonblocking endpoint lock and keep the global critical section DB-only.
- Worker ignores API settings reservation once it has any past load job

The new reservation check skips the hold whenever `endpoint_id in load_jobs`. That map also keeps finished jobs: after a successful auto-load the job stays in the map with state "loaded". `_studio_load_outcome` only pops it on failure or when the alias is found unloaded again, and once the candidate row reads loaded it is never called. So after one auto-load on an endpoint, that worker stops honouring an API Save-settings reservation on it. The next check only blocks while its own job is `loading`, so the worker goes on admitting trials onto the model the API is about to drain and reload. That defeats the drain-before-reload guarantee, and those trials run against a changing context or lanes setting. Fix: exempt the endpoint only while this worker's own load is actually in flight.
- Correct the documented advisory-lock signature.

The new sections establish that reservation creation and worker count-and-claim use one shared transaction lock. The one-key and two-key PostgreSQL advisory-lock forms are different locks, so the existing signature is not harmless shorthand. Update the existing admission description:
- One global advisory lock serializes every load across all endpoints and users.

The `pg_advisory_xact_lock` key is constant (`0x474521`). The request transaction holds the lock until commit. `begin_load` also awaits `_target` while it holds the lock. `_target` makes an external network probe. A slow or unreachable Studio endpoint therefore blocks loads for every other user, and blocks worker auto-loads, until that probe times out. Derive the lock key from `endpoint_id` so that only loads on the same endpoint wait for each other. The row lock from `_lock` already serializes the same endpoint, so check whether the global lock is needed at all.

✅ Confirmed as addressed by @davidbzyk

## files/bb7ed299-f6c3-4e6e-9466-98d3a817711d/sha256-ef51aa9b893396950e633cbb3__67R67tg/steps/validator/verifier/reward-details.json

- Treat an empty build mapping as a build

When a task service uses the valid `build: {}` form, the existing admission code treats it as a build rooted at `.`, but this falsey check omits `additional_contexts`. A Dockerfile for that service can therefore still resolve `FROM <frozen-alias>` through the mutable daemon tag, preserving the cross-job race this change is intended to close.
- Parse supported Compose tags before generating pins

When a valid Compose file contains `!reset` or `!override`, `yaml.safe_load` raises and this catch silently drops the entire document. Those tags are explicitly admitted by `compose_networks` and covered by its tests, so an alias used by another service or build in the same document receives no pin and reopens the shared-daemon race; reuse the repository's Compose-aware parsing rather than maintaining a second, narrower interpretation. CLAUDE.mdL9-L9
- Honor later Compose image overrides

When an earlier Compose file assigns a service a frozen alias and a later `extra_docker_compose` file intentionally replaces it with an unrelated image, this loop retains the pin discovered in the earlier document. Because the generated overlay is appended last, it changes the effective service back to the earlier digest instead of preserving Compose's normal later-file override; pin selection needs to reflect the effective merged service definition.
- Preserve the output tag for services that build

When a Compose service declares both `build` and `image`, the `image` value is the output tag for the newly built image, not merely an input to start. The submission path nevertheless freezes every `services.*.image`, so this assignment can replace that output tag with `repository@sha256:...`; Compose then cannot tag the build with the immutable digest reference and the accepted task fails instead of running its built image. Such services need the pinned build contexts but must retain their declared output image name.
- Keep plain Docker for maps containing no aliases

When a task already names a central `repository@sha256` directly, admission records the supported shape `{pinned: pinned}`; this truthy check still selects `PinnedDockerEnvironment` even though `pin_overlay` explicitly filters that map to no aliases and writes nothing. Such jobs now unnecessarily require the Harbor executable's Python environment to import `ge_core` and can fail before execution in installations where plain Harbor previously worked, so the custom environment should be selected only when at least one key actually differs from its frozen reference. CLAUDE.mdL11-L11

## files/c09a9c98-da20-4b20-b1a9-e1e16956bae2/sha256-3337aa186b443a994c142005f__gPcZ96A/steps/validator/verifier/reward-details.json

- Keep completed rounds reachable beyond the page cap

When a benchmark has more than `settings.max_page_size` completed rounds (500 by default), the API clamps this request while still reporting the larger `page.total`; with the offset fixed at zero and the completed-round navigation removed, every row after the first 500 becomes unreachable. Preserve pagination controls or explicitly fetch all pages before rendering the combined table.
- Restore a unique key for leaderboard rows

When two contributors complete the same round for the same configuration, both rows have this identical key because the service groups rows by configuration, submitter, and round number but omits the submitter from the response. React can therefore reuse or reconcile the wrong `<tr>` when scores reorder or the query refreshes; retain an index component as before or expose a stable unique row identifier.
- Recover when the incomplete-round offset becomes stale

When the user is viewing the last incomplete round and that round becomes complete before the focus-triggered refetch, the saved offset can move past the new total; the API then returns `nearestIncompleteRound: null` even if earlier incomplete rounds remain. This conditional hides both the round and its navigation, leaving those remaining rounds inaccessible until the leaderboard is unmounted, so reset or clamp the offset when the requested page is empty.
- Recover an invalid incomplete-round offset.

If the selected last incomplete round completes, a stale-query refetch can return a smaller total and no selected round. The component then hides both navigation buttons while retaining the invalid `incompleteOffset`. Clamp the offset to the new total, or reset it to `0` when no incomplete rounds remain.

✅ Confirmed as addressed by @davidbzyk
- Use a submitter-scoped identifier in the row key.

The leaderboard groups completed rounds by `config_digest`, `round_submitter`, and `round_number`. Different submitters can therefore produce rows with the same `configuration.digest` and `roundNumber`. The API omits `round_submitter`, so the page creates duplicate React keys.

Expose a stable, non-sensitive row identifier that incorporates `round_submitter`, or include an equivalent discriminator in the key. The collision can affect React reconciliation, but the evidence supports a localized rendering issue, not a major data-integrity or workflow failure.

## files/c9c0543f-d607-4687-8866-8a6d9d6a2d06/sha256-dd47da485797ab11761d341ba__egRLZhZ/steps/validator/verifier/reward-details.json

- Dump and manifest can disagree

If the Mac stops after `ge.dump` is replaced but before `ge.json` is replaced, the only dump is paired with last night’s size, hash, and Alembic head. Cleanup removes the new manifest, and the next run does not check the pair. Keep the previous matching pair until both new files can be published or recovered together.
- Damaged CAS copies stay damaged

If a local CAS file is truncated or damaged, `--no-clobber` skips it because its name already exists. The nightly run can then report a successful copy without checking the file’s bytes against its content-based name. Check existing files and repair bad copies so the Mac does not keep a damaged backup.
- Publish the dump and manifest as one atomic generation

If the process is interrupted after the first `mv`, or the second `mv` fails (for example, because `ge.json` is locked or has become a directory), the previous good dump has already been destroyed while its old manifest remains. This contradicts the promised failed-run behavior and can leave the only local backup paired with the wrong hash and Alembic head; publish both files through a generation directory or another single atomic pointer swap.
- Verify existing CAS files instead of blindly skipping them

After the first copy, any truncated or bit-rotted local CAS file remains indefinitely because `--no-clobber` treats an existing destination as an item to skip, allowing this command to report success without repairing or rejecting the bad backup. The gcloud reference explicitly says this flag does not overwrite existing destination files and prints them as skipped; add checksum verification for existing objects so a corrupt local copy fails the night or is safely replaced.
- Keep downloaded CAS artifacts private

On a multi-user Mac, this download runs without the `umask 077` that protected the previous backup puller, while the installer also creates the destination under the caller's ordinary umask. Consequently, task bundles and run outputs copied from the private CAS can be created with group/world-readable modes even though the database dump beside them is deliberately mode 0600; set a private umask and ensure the CAS destination and downloaded files are not accessible to other local users.

## files/cac13674-eb13-4d51-b943-41ae9a38873e/sha256-ff0383747ab59eb55720f4224__TppWXqY/steps/validator/verifier/reward-details.json

- Worker signing key exposed

The new grant lets the VM's runtime service account read the admission private key. The API and identity-sync containers use host networking and are not covered by the web-only metadata restriction, so a compromised API container can obtain that account's token and read the worker-only key directly from Secret Manager. It could then mint build admissions despite not mounting the key file. How this was verified: The API can reach the VM metadata token, and that token's service account is granted access to the admission private-key secret.
- Disabling VM removes signer secrets

If `main_vm_enabled` is turned off, Terraform removes all four new secret containers, including the two reserved for the independent signer. Their PEM versions were uploaded outside Terraform state, so turning the VM back on cannot restore those versions; the signer requires a manual recovery upload.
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
- Preserve runner authority secrets when disabling the VM

Setting the documented `main_vm_enabled` switch to `false` makes this `for_each` empty, so the next apply deletes all four Secret Manager containers and every uploaded key version, including the signer-only publication private key and admission public key. Secret deletion is irreversible and includes all versions, so an ordinary VM teardown can destroy the stable authority needed to verify existing publications or restore the signer (Secret Manager documentation). Keep these long-lived trust containers independent of the VM switch or protect them from destruction.
- Keep the admission private key out of the shared VM identity

This grant is to the VM-wide runtime service account, not specifically to the worker container. The API and identity-sync containers also run under that VM with host networking and can reach the metadata token endpoint—the nftables rule blocks only the web container's UID—so an API compromise can mint a runtime token and read `ge-main-runner-admission-private` directly from Secret Manager despite not mounting the file. That key permits forging build admissions accepted by the trusted signer; isolate the evaluator behind a distinct workload identity or provision the key without leaving its secret readable by the shared runtime account.

## files/cea3643f-085f-429b-b1b9-38e179ee7ad7/sha256-ddd42f9bea2c68d68c040a99d__j8mZbWT/steps/validator/verifier/reward-details.json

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

## files/d48a9074-bd9e-4b8a-9b91-5bbd2b75d3d8/sha256-f75fa4c8344ecee657284cafa__jjAz3CM/steps/validator/verifier/reward-details.json

- Remove the partial public key file after write failures

If creation of the public file succeeds but its write or close raises `OSError` (for example, because the filesystem runs out of space), this handler deletes only the private file and leaves a truncated public file behind. Every subsequent call then raises `FileExistsError`, so the documented one-shot setup cannot be retried without manual cleanup; remove the public file created by this invocation as part of the failure path as well.
- Make the documented key helper command runnable

When an operator copies this command, the shell cannot execute the helper: the added file is mode 0644 and has no shebang, so it exits with `Permission denied` instead of generating keys. Document an explicit interpreter invocation such as `uv run python ...`, or make the script executable with an appropriate shebang. CLAUDE.mdL42-L45
- Reject collisions with every runner activity queue

When an operator sets `runner_image_task_queue` equal to `run_task_queue`, `control_task_queue`, or an explicit `local_task_queue`, this validator accepts the configuration even though Temporal can then distribute activities to incompatible pollers on the shared queue. That causes ordinary workers or the signing worker to receive unregistered activity types and fail work nondeterministically; validate the signing queue against all other activity queues, including deployment-scoped names produced by `for_deployment()`.
- Derive image providers from the lane registry

This creates a second provider registry independent of `ge_core.lanes.LANES`: adding a new VM lane there while omitting this map leaves the lane accepted by the existing completeness guard but makes `RunnerImageRequest` reject it and `expected_entrypoint()` fail with `KeyError`. Put the runner module on the existing lane row and derive the image-capable providers from that single registry so provider additions cannot leave these paths inconsistent. CLAUDE.mdL9-L10
- Derive the runner build directory from data_dir

When a deployment moves `GE_DATA_DIR` to durable storage, this relative default continues writing runner build snapshots beneath the process working directory instead of the configured data root. That makes the new builder the exception to `storage_root`, `runner_work_dir`, and `secrets_root`, and on a release worktree can leave its recoverable work on the wrong filesystem; make this field optional and expose a `Settings` property that falls back to `data_dir / "runner-builds"`.
- Model compromise of the runner signing authority

This addition describes only what the signature binds, but a stolen builder private key can mint an apparently valid publication for any shape-valid runner digest trusted by every runtime using the public key. The page's own Review contract requires new credentials, trust boundaries, and privileged operations to be represented, so the signing key and builder boundary need an asset/control or TM-17 treatment covering access, compromise, rotation, and revocation rather than only a format note.

## files/dd453691-af54-4ed2-b2e0-b27f94d177b1/sha256-3337aa186b443a994c142005f__8S7Ayzo/steps/validator/verifier/reward-details.json

- Keep completed rounds reachable beyond the page cap

When a benchmark has more than `settings.max_page_size` completed rounds (500 by default), the API clamps this request while still reporting the larger `page.total`; with the offset fixed at zero and the completed-round navigation removed, every row after the first 500 becomes unreachable. Preserve pagination controls or explicitly fetch all pages before rendering the combined table.
- Restore a unique key for leaderboard rows

When two contributors complete the same round for the same configuration, both rows have this identical key because the service groups rows by configuration, submitter, and round number but omits the submitter from the response. React can therefore reuse or reconcile the wrong `<tr>` when scores reorder or the query refreshes; retain an index component as before or expose a stable unique row identifier.
- Recover when the incomplete-round offset becomes stale

When the user is viewing the last incomplete round and that round becomes complete before the focus-triggered refetch, the saved offset can move past the new total; the API then returns `nearestIncompleteRound: null` even if earlier incomplete rounds remain. This conditional hides both the round and its navigation, leaving those remaining rounds inaccessible until the leaderboard is unmounted, so reset or clamp the offset when the requested page is empty.
- Recover an invalid incomplete-round offset.

If the selected last incomplete round completes, a stale-query refetch can return a smaller total and no selected round. The component then hides both navigation buttons while retaining the invalid `incompleteOffset`. Clamp the offset to the new total, or reset it to `0` when no incomplete rounds remain.

✅ Confirmed as addressed by @davidbzyk
- Use a submitter-scoped identifier in the row key.

The leaderboard groups completed rounds by `config_digest`, `round_submitter`, and `round_number`. Different submitters can therefore produce rows with the same `configuration.digest` and `roundNumber`. The API omits `round_submitter`, so the page creates duplicate React keys.

Expose a stable, non-sensitive row identifier that incorporates `round_submitter`, or include an equivalent discriminator in the key. The collision can affect React reconciliation, but the evidence supports a localized rendering issue, not a major data-integrity or workflow failure.

## files/e39b94ca-538a-4d93-a39e-047662f0482c/sha256-3fe44527a43a6289c234af81f__z4D4ebr/steps/validator/verifier/reward-details.json

- Prevent duplicate log entries after restarting the stream

Whenever this task is stopped and restarted, `main()` resets the cursor to the current time minus `--since` (10 minutes by default), while this append mode preserves the existing dated files and no `insertId` deduplication occurs. Every entry in that overlap is therefore written again—potentially a much larger overlap with `GE_LOGS_SINCE`—which corrupts counts and incident timelines; persist the cursor or deduplicate entries before appending.
- Re-read an overlap before advancing the receive-time cursor

When a Cloud Logging entry becomes queryable more than 10 seconds after its `receiveTimestamp`, this pass can return no entry and still advance the cursor past that timestamp. Every later query uses `receiveTimestamp > cursor`, so the delayed entry is permanently absent from the local production logs. Use an overlapping receive-time window with `insertId` deduplication, or another durable watermark strategy, rather than treating this fixed lag as a closed window.
- Page through entries that share a receive timestamp

When more than `PAGE` entries share one `receiveTimestamp`, halving cannot split that group. Once the range reaches the one-nanosecond guard, only the first 1,000 returned entries are appended and the cursor advances to their shared timestamp; the strict `>` lower bound then excludes every omitted entry forever. Follow the logging API's pagination token or retain a tie-breaker such as `insertId` instead of advancing while a response is still full.
- Surface gcloud stderr when a read fails

For any authentication, permission, project, or filter error, `gcloud()` captures stderr but `str(CalledProcessError)` only reports the command and exit status. The stream consequently retries forever while hiding the actual diagnostic needed by the operator to correct a permanent failure; include the captured `exc.stderr` in this message or otherwise distinguish and report non-transient errors.
- Read the project from the same Terraform target

The checked main-VM task gets the instance name from `infra/control-plane/dev` but gets its project from the operator's unrelated ambient gcloud configuration. If that active project differs but is accessible, the command succeeds against the wrong project and silently streams no relevant entries; expose `project_id` as a Terraform output and derive both values from the same state, while retaining the environment variable only as an explicit override. CLAUDE.mdL10-L10
- Drain backlogged windows before sleeping

When the requested history or sustained log rate fills a page, `poll()` deliberately shrinks the range until it returns fewer than 1,000 entries and processes only that one subwindow, but the outer loop then sleeps five seconds unconditionally. This caps catch-up throughput below roughly 200 entries per second, so an error storm above that rate makes the cursor fall progressively farther behind and the advertised stream never returns to live logs; continue polling without sleeping until the cursor reaches the current closed-window boundary.

## files/efbc0532-59e9-4afa-8cc1-8c7197daaad5/sha256-b29f4042f815ab47fd5c50674__iMFj6JW/steps/validator/verifier/reward-details.json

- Help cards remain open after dismissal

Clicking a focused help button twice leaves its card visible, because `group-focus-within:block` overrides the unpinned state. Escape also leaves a hovered card visible through `group-hover:block`.
- Help card vanishes on hover

When someone moves the pointer from the `?` to its help card, the gap created by `mt-1` ends the wrapper's hover state. The card disappears before they can move onto it. Keep the gap inside the hover area.
- Escape leaves hovered help open

When the card is open because the pointer is over `?`, pressing Escape only blurs the button. If the button was not focused, hover keeps the card open. Make Escape dismiss the hovered card too.
- Blur the help button when toggling it closed

When a clicked help card is clicked a second time, `pinned` becomes false but the forced focus remains on the button, so `group-focus-within:block` overrides `hidden` and the card stays visible while `aria-expanded` reports false. This is especially noticeable on touch devices, where the same control cannot dismiss a card that may cover nearby fields; blur the button when closing or otherwise make the rendered visibility follow the toggle state.
- Align help by grid column instead of field position

When the API supplies a fourth sampling registry row—as the existing `Min-p` extensibility test already simulates—that field starts in the first column of the next grid row, but this condition treats it as a right-edge field merely because it is last. Its 15rem card is therefore positioned mostly to the left of the form and can go off-screen in the launcher or server card; choose the alignment from `index % 3` rather than whether the field is last.

## files/f7b16fec-6fa2-4e5f-b751-d2735613764f/sha256-ddd42f9bea2c68d68c040a99d__VKXzqcp/steps/validator/verifier/reward-details.json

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

## files/fb8a1de7-8413-4a99-8007-2c57e2bb7b46/sha256-4088a0ab2ae74f8307e496c6f__ZMCqupV/steps/validator/verifier/reward-details.json

- Empty mirror list passes installation

When `GE_BACKUP_MIRRORS` contains only spaces, `mirrors` bypasses the default and its validation loop runs zero times. Nightly backup then reports success without copying any run data.
- Changed files go unchecked

This mirror test checks the `gcloud storage rsync` command, but its fake `gcloud` never copies a file. The test would pass even if a newer cloud file failed to replace the local one. Add a file-backed check for that replacement, since live run data can change after its first backup.
- Refresh the verification after the review fix

This verification predates the 14:41 review-fix commit and still records 67 passing tests, but the final tree adds `test_a_drive_agent_from_before_mirrors_must_name_its_mirror_folder`: this file now contributes 53 collected cases and `test_db_dump_script.py` contributes 15, for the 68 reported in the commit evidence. Re-run or accurately update the attestation so the OKF note describes the reviewed tree rather than the pre-fix tree.

AGENTS.md reference: AGENTS.md:L3-L5
- Avoid self-conflicting locks for a shared destination

When `GE_BACKUP_MIRROR_DEST` is configured to the same directory as `GE_BACKUP_CAS_DEST`, which the installer currently permits, the CAS phase retains an exclusive lock on that directory's `.ge-backup.lock` through fd 8. This second nonblocking lock attempt opens the same file through fd 7 and conflicts with the process's existing lock, so every mirror run is reported as blocked by “another backup run.” Either reuse the CAS lock for this configuration or reject equal destinations during installation.
- Update the runbook description for the third backup surface

The body now correctly says the agent performs three operations, but the runbook's frontmatter description still advertises only the database dump and CAS copy. Catalogs and search results that consume this metadata therefore omit the newly added `jobs/` and `skill2env/` recovery surface; update the description so the OKF note states the behavior this change actually introduced.

AGENTS.md reference: AGENTS.md:L3-L5
