---
name: aikido-dependency
description: Triage an Aikido email about a vulnerable dependency in the repository. Use for any alert from hello@aikido.dev that names a package and a severity.
---

# Aikido dependency finding

The repository's own protocol is the runbook your instructions name. Read it first: the plan you
write follows it.

1. From the email take the package, the severity and the issue ID in its `app.aikido.dev/issues/`
   link. The email names no CVE and no version, so those come from the steps below.
2. Call `locked_copies` for the package. It lists every copy, checked against OSV.dev, with the
   floor that clears each one. No floor on a vulnerable copy means no release clears every advisory,
   so the plan says so instead of naming a version. No rows means `not_affecting` with the signal
   `package absent`.
3. Look for earlier work: `search_pull_requests` for the issue ID and for the package, and
   `git_history` for the package. A merged fix makes it `already_fixed` only if every copy now reads
   not vulnerable. An open pull request for it makes it `duplicate`.
4. The floors differ per major line, and the fix covers each line the repository locks. Read
   `/evidence/locked-copies.json` when you need an advisory's detail.
5. Decide. Copy the signals from `/policy/complexity.toml` that fit: `one manifest`, `several
   lockfiles`, `transitive copies`, `two majors`, `major jump`. `affected` lists the manifests,
   lockfiles and floor test the fix would change. The plan names the exact versions and has a step
   for each runbook section that changes or checks the repository; code opens the pull request.
