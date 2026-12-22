---
type: adr
title: "ADR-0089: The app admits refinement jobs and gives each one its GitHub token"
description: "The refinement service asks the app before each job. The app checks the workflow, the balance and GitHub, fixes the commit, and gives a running job short-lived tokens for that one repository."
resource: "services/api/src/ge_api/services/refinement_jobs.py"
tags:
  - adr
  - refinement
  - authorization
  - repo-sources
status: stable
timestamp: "2026-12-22"
sources:
  - "services/api/src/ge_api/services/refinement_jobs.py"
  - "services/api/src/ge_api/services/google_callers.py"
  - "services/api/src/ge_api/routers/internal_refinement.py"
  - "services/api/src/ge_api/db/tables/refinement.py"
  - "web/src/app/api/internal/refinement/[...path]/route.ts"
related:
  - "okf/adrs/adr-0046-prepaid-launch-gate.md"
  - "okf/adrs/adr-0085-app-write-token.md"
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0088-workflow-repository-link.md"
  - "okf/architectures/repo-sources.md"
  - "okf/architectures/security-threat-model.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1381"
  - "https://linear.app/standard-environments/issue/STA-1241/implement-production-version"
---

# ADR-0089: The app admits refinement jobs and gives each one its GitHub token

## Status

Accepted on 2026-12-22 for [STA-1381](https://linear.app/standard-environments/issue/STA-1381).
The routes are built and off: both account settings are empty by default, and nothing
calls them yet. A person's saved keys and sign-ins are not handed over here; that is
[STA-1435](https://linear.app/standard-environments/issue/STA-1435).

## Context

The refinement service ([ADR-0086](adr-0086-refinement-service.md)) runs jobs for people
who are not at the page. The app holds what a job needs: the balance, the workflow's
repository ([ADR-0088](adr-0088-workflow-repository-link.md)) and the GitHub App's tokens
([ADR-0085](adr-0085-app-write-token.md)). ADR-0086 says the service asks before each job
and each call carries a Google identity. It left open how the app tells one job from
another: every job's machine runs as the same Google account.

## Decision

1. **The app admits each job.** The service names a job, its round, the person, the
   workflow, the machine type, whether the job may push, and the hash of a new key. The app
   checks that the account is active, that it owns the workflow, and that its organization
   may launch ([ADR-0046](adr-0046-prepaid-launch-gate.md)). A refusal records nothing.
2. **The app chooses the repository and commit.** The service never names either. A
   round's first job fixes the linked repository, the folder and the default branch's
   newest commit, and the round's other jobs get the same ones. Unlinking the workflow, or
   linking it elsewhere, changes the next round only. Every new job asks GitHub again
   whether the App is installed and the person may read the round's repository. If not, or
   once the repository is disconnected, the job is refused before a machine starts.
3. **Asking again is safe.** The same job with the same details gets the same answer.
   With any other detail it is refused, so a second key cannot take a job over.
4. **Each job has a key of its own.** The app stores its SHA-256, and a job sends the key
   beside its Google identity. A wrong key and an unknown job get the same 404. The
   service hands the key to that job alone, and never writes it in clear in a job
   definition, a log or a record.
5. **Two callers, two sets of rights.** Each has one Google account:

   | Route under `/internal/refinement` | Service | Job |
   | -- | -- | -- |
   | `POST /jobs`: admit a job | yes | no |
   | `POST /jobs/{id}/github-token`: read or write token | yes | its own |
   | `POST /jobs/{id}/finish`: end a job | yes | its own |
   | `POST /workflows/{id}/github-token`: read token, no job | yes | no |

   The service's account can act for every owner: it can start a job for any of them and
   get tokens for the repository they linked. That access is on trust; no approval by the
   owner is asked for here. The app does not start when both settings name one account.
6. **Tokens are for one repository and never stored.** A job says whether it will read or
   write, and gets no more than that. A job admitted only to read never gets a token that
   can push, and no job does once the workflow is deleted; reading goes on until the job
   ends. Each request checks again that the job runs, that the account is active and still
   connects the repository, and that GitHub lets that person read it, or push to it for a
   write token. Wherever the app waits for GitHub, for a job or a token, it reads its own
   rows before and again after the answer; the second look decides, and when it refuses,
   the app asks GitHub to end the token it just made.
7. **A job that ends gets no more tokens.** The service says when a job has ended, also
   when its machine died. A job may say it itself. The first end stands. A token already
   given still works until GitHub ends it, an hour after it was made.
8. **These routes face the internet.** The API listens only inside its own machine, so the
   web app passes on these four routes and no other. No session guards them. The check of
   the Google identity is the only door: Google's signature, its expiry, the app's own
   address as the audience, and one of the two account names. A token that does not name
   them is refused without a call to Google. With an account's setting empty, the routes
   answer 404.

## Alternatives considered

- **A Google account for each job.** Google would tell jobs apart, but the service would
  need the right to make accounts and grant them roles, which is far more than it has.
- **Trust the shared account alone.** A job works on files an agent wrote. One that was
  taken over could ask for a token to any other person's repository.
- **Let only the service ask for tokens, and pass them on.** A job can outlast an hour, so
  the service would need a way into a running machine.
- **One token at admission.** It would end during a long job, and every job would hold the
  right to push, also while it only reads.

## Consequences

- Nothing in the app ends a job by itself, and there is no time limit. Until finish is
  called, the job counts as running, and its key can get tokens while the account is
  active and the repository connected.
- [STA-1371](https://linear.app/standard-environments/issue/STA-1371) makes the service
  call finish for every job when the cloud reports its end: finished, failed, out of time,
  machine lost or never started. The cloud sends no report for a job it refused to take,
  so the service must also call finish when it had admitted a job that was then refused.
- An empty balance stops the next job, never one that runs.
- `web/src/proxy.ts` lists the same four routes, since they carry no session. A route added
  later needs a line there, in the relay and in the table above.
- GitHub is asked during the request, so a job cannot start while GitHub is down. The
  service gets a 502 and may ask again.
