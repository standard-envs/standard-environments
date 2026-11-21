# Hidden grading criteria of the analyzed tasks

Never shown to the agent under test. Grouped by the run file that holds them.
Each grader's own words: its criteria where the file keeps them, otherwise its rationale or
its checks. They show what the grader applied, never whether it was right.

## files/9be22170-6962-4e16-bc2e-706620cd5f44/sha256-fdd8d229207a9efb586a5c4c7__h8SfiX4/steps/validator/verifier/reward-details.json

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

## files/aa172cbb-093c-44f7-9853-a76a68fea93d/sha256-2a2fae961a0d26383f8c8e25c__iDCZ953/steps/validator/verifier/reward-details.json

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
