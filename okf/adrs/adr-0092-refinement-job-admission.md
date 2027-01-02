---
type: adr
title: "ADR-0092: The app admits refinement jobs and gives each one its GitHub token and model access"
description: "The refinement service asks the app before each job. The app checks the workflow, the balance and GitHub, fixes the commit, and gives a running job short-lived tokens for that one repository and for the steps of the one run it reads, the team database saved for its lane or workflow, and one model key, proxy or sign-in for each role."
resource: "services/api/src/ge_api/services/refinement_jobs.py"
tags:
  - adr
  - refinement
  - authorization
  - repo-sources
status: stable
timestamp: "2027-01-02"
sources:
  - "services/api/src/ge_api/services/refinement_jobs.py"
  - "services/api/src/ge_api/services/refinement_linear.py"
  - "services/api/src/ge_api/services/refinement_roles.py"
  - "services/api/src/ge_api/services/refinement_access.py"
  - "services/api/src/ge_api/services/refinement_credentials.py"
  - "services/api/src/ge_api/services/refinement_runs.py"
  - "services/api/src/ge_api/services/refinement_collected.py"
  - "services/api/src/ge_api/services/workflow_databases.py"
  - "services/api/src/ge_api/db/tables/workflow_databases.py"
  - "services/api/src/ge_api/services/google_callers.py"
  - "services/api/src/ge_api/routers/internal_refinement.py"
  - "services/api/src/ge_api/routers/refinement.py"
  - "services/api/src/ge_api/services/live_changes.py"
  - "services/api/src/ge_api/db/tables/refinement.py"
  - "packages/ge-core/src/ge_core/gcp_batch/objects.py"
  - "services/worker/src/ge_worker/refinement_ends.py"
  - "web/src/app/api/internal/refinement/[...path]/route.ts"
related:
  - "okf/adrs/adr-0040-cli-api-proxy.md"
  - "okf/adrs/adr-0046-prepaid-launch-gate.md"
  - "okf/adrs/adr-0085-app-write-token.md"
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0088-workflow-repository-link.md"
  - "okf/adrs/adr-0099-refinement-sessions-kept-for-the-admins.md"
  - "okf/adrs/adr-0108-workflow-lane-deletion.md"
  - "okf/architectures/live-events.md"
  - "okf/architectures/compute-usage-metering.md"
  - "okf/architectures/repo-sources.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/trace-data.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1381"
  - "https://linear.app/standard-environments/issue/STA-1435"
  - "https://linear.app/standard-environments/issue/STA-1390"
  - "https://linear.app/standard-environments/issue/STA-1420"
  - "https://linear.app/standard-environments/issue/STA-1415"
  - "https://linear.app/standard-environments/issue/STA-1441"
  - "https://linear.app/standard-environments/issue/STA-1646"
  - "https://linear.app/standard-environments/issue/STA-1431"
  - "https://linear.app/standard-environments/issue/STA-1854"
  - "https://linear.app/standard-environments/issue/STA-1637"
  - "https://linear.app/standard-environments/issue/STA-1667"
  - "https://linear.app/standard-environments/issue/STA-1757"
  - "https://linear.app/standard-environments/issue/STA-2048"
  - "https://linear.app/standard-environments/issue/STA-2051"
  - "https://linear.app/standard-environments/issue/STA-1241/implement-production-version"
---

# ADR-0092: The app admits refinement jobs and gives each one its GitHub token and model access

## Status

Accepted on 2026-12-22 for [STA-1381](https://linear.app/standard-environments/issue/STA-1381)
and [STA-1435](https://linear.app/standard-environments/issue/STA-1435), which added
decisions 10 to 12 and the end date in decision 7. Decision 13, the two notice routes,
was added the same day for
[STA-1390](https://linear.app/standard-environments/issue/STA-1390); no page listens yet.
Decision 14, the run a job reads, was added the same day for
[STA-1420](https://linear.app/standard-environments/issue/STA-1420), and decision 15, a
job's machine time, on 2026-12-23 for
[STA-1415](https://linear.app/standard-environments/issue/STA-1415). It was changed the
same day for [STA-1485](https://linear.app/standard-environments/issue/STA-1485): a job is
charged for the machine Google says it had, not for the one the service named.
Decision 16, the owner's saved choice of a credential, was added on 2026-12-23 for
[STA-1441](https://linear.app/standard-environments/issue/STA-1441); a workflow's and a
lane's settings pages show it since the same day. Decision 17, the team database, was added
the same day for [STA-1431](https://linear.app/standard-environments/issue/STA-1431); a
workflow's and a lane's settings pages save it since 2026-12-24. The route for a job's
sessions was added on 2026-12-24 with
[ADR-0099](adr-0099-refinement-sessions-kept-for-the-admins.md). The routes are built and off:
both account settings are empty by default.

## Context

The refinement service ([ADR-0086](adr-0086-refinement-service.md)) runs jobs for people
who are not at the page. The app holds what a job needs: the balance, the workflow's
repository ([ADR-0088](adr-0088-workflow-repository-link.md)) and the GitHub App's tokens
([ADR-0085](adr-0085-app-write-token.md)). ADR-0086 says the service asks before each job
and each call carries a Google identity. It left open how the app tells one job from
another: every job's machine runs as the same Google account.

## Decision

1. **The app admits each job.** The service names a job, its round, the person, the
   workflow, the lane whose settings apply (empty for none), the machine, whether the
   job may push, the job's roles, and the hash of a new key. The machine is the id and
   region of the Google Batch job it will create, the machine type, the disk size and
   whether it has a public address. The app checks that the
   account is active, locks the owned workflow `FOR SHARE` (serializing with lane
   deletion's `FOR NO KEY UPDATE`), checks that neither the job's lane nor its run's lane
   has an open removal—and for lane-less Master jobs (`lane == ""`), that no lane in the
   workflow has an open removal (`409 lane_deleting`,
   [ADR-0108](adr-0108-workflow-lane-deletion.md))—that its organization may launch
   ([ADR-0046](adr-0046-prepaid-launch-gate.md)), and that every role has a credential it
   can use (decision 10). A refusal records nothing. The lane belongs to the round, so a
   job with another lane cannot join it.
2. **The app chooses the repository and commit.** A round's first job fixes the
   repository and folder from the lane override or workflow default
   ([ADR-0088](adr-0088-workflow-repository-link.md)) and the default branch's newest commit. Its other jobs use the pin.
   Changing or clearing a link changes the next round only. Every new job asks GitHub again
   whether the App is installed and the person may read the round's repository. If not, or
   once the repository is disconnected, the job is refused before a machine starts.
   Custom requests can provide `expected_repository` with the positive numeric GitHub
   `repository_id` and `folder` chosen when the app forwarded the start. Admission
   compares the pair against the authorized link for a new round and the pin for a
   stored round, including when the round is stored by another request. A mismatch
   answers `409 repository_changed`.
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
   | `POST /jobs/{id}/run`: the run it reads, and a token for that run's steps | no | its own |
   | `POST /jobs/{id}/database`: the team database saved for its lane or workflow | no | its own |
   | `POST /jobs/{id}/linear`: read a listed issue or request a phase comment | no | its own |
   | `POST /jobs/{id}/mcp`: an MCP call for its owner, where a build serves it (decision 22) | no | its own |
   | `POST /jobs/{id}/eval-inputs`: verified identity and UTC run times for selected ended runs | no | its own |
   | `POST /jobs/{id}/session`: keep a session of its agents for the admins ([ADR-0099](adr-0099-refinement-sessions-kept-for-the-admins.md)) | no | its own |
   | `POST /jobs/{id}/roles/{role}/access`: a role's model key or sign-in | no | its own |
   | `POST /jobs/{id}/roles/{role}/sign-in`: send a renewed sign-in back | no | its own |
   | `POST /workflows/{id}/github-token`: read token for the selected scope, with pull access | yes | no |
   | `POST /workflows/{id}/agent`: the CLI, model and effort its owner picked | yes | no |
   | `POST /notices`: something of a person's changed | yes | no |
   | `POST /jobs/{id}/notices`: something the job works on changed | yes | its own |

   The service's account can act for every owner: it can start a job for any of them and
   get tokens for the repository they linked. That access is on trust; no approval by the
   owner is asked for here. The app does not start when both settings name one account.
   The workflow token route takes an optional JSON body with `lane` and
   `expected_repository`. A named lane uses its override if present. Otherwise the workflow link applies.
   The result includes the numeric GitHub `repository_id`.
6. **Tokens are for one repository and never stored.** A job says whether it will read or
   write, and gets no more than that. A job admitted only to read never gets a token that
   can push, and no job does once the workflow is deleted; reading goes on until the job
   ends. GitHub can't limit a token to a branch: one that can push reaches any branch that
   GitHub's own rules leave open to the App, so an owner should protect the main branch.
   Wherever the app waits for GitHub, for a job or a token, it reads its own rows
   before and again after the answer, and the second look decides. It holds no database
   connection while it waits. A token goes out, and a job is admitted, only when that look
   finds everything the answer rests on unchanged:

   | What a token or an admission rests on | First look | Second look |
   | -- | -- | -- |
   | The account it is for | active | active, and the same account |
   | The job, on a job's route | admitted, not ended, in time, its key fits | the same checks |
   | The right to push, for a write token | admitted to write, workflow not deleted | the same checks |
   | The selected link, on the workflow token route | there, matches any expected pair | same repository, still matches any expected pair |
   | The selected link, for a round's first job | there, matches any expected pair | same repository and folder, or an authorized pin that fits the request |
   | The round, for a new job | none yet, or stored | the same, or stored meanwhile by another job: its folder and commit then count |
   | The credential each role runs on, for a new job | chosen | the same one |
   | The repository's connection | there; for a job, the one its round fixed | the same one, for the same repository |
   | The App's installation GitHub is asked through | read from the connection | the same one |
   | The GitHub user whose access is asked about | read from the connection | the same one |

   Between the looks GitHub says whether the App is installed and whether that user may
   read the repository, or push to it for a write token. A changed connection that still
   matches any expected pair answers `disconnected`. A change that lands after
   the second look, or on GitHub after its answer, does not reach the token on its way:
   nothing in the app ends it, and GitHub does an hour after it was made.

   The app also makes a read token to ask GitHub its questions. Every token it made for a
   call, but the one it hands out, is ended before the call is over: when the job is
   admitted, when anything refuses or fails, when the caller hung up while GitHub
   answered, and when the server cancels the call. Three cases are left to GitHub, which
   ends each token an hour after it was made: GitHub fails at ending it, which the log
   says with the job's or workflow's id; the call is cancelled while GitHub is making the
   token, so the app never learns it; and the caller hangs up after the app's last check,
   while the answer is on its way. No token is logged or stored.

   The workflow's token also has `pull_requests: read`, so the service can ask whether a
   pull request was merged; a job's read token has not. The app checks the owner's access
   on a plain read token, then makes the one it hands out. An installation that does not
   hold the permission gets no workflow token, also not to ask anything else: the service
   hears `permissions_not_approved`, naming the permission and the installation's page.
7. **A job that ends gets nothing more.** The app's worker ends a job when Google Batch
   says it is over (decision 15). The service may say it sooner, and so may the job
   itself. The first end stands. If nobody says it, the job's access ends 16 days after
   its admission, which is how long any job's gateway
   key works (`VIRTUAL_KEY_DAYS`). A GitHub token already given still works until GitHub
   ends it, an hour after it was made.
8. **These routes face the internet.** The API listens only inside its own machine, so the
   web app passes on the routes in decision 5. A session's batch may have 64 MB, as
   a live workflow's may, and any other body 256 KB. The web app stops waiting when its caller
   leaves, and sets no deadline of its own, since the API may ask GitHub up to nine times
   in one call. No session guards the routes. The check of the Google identity is the only
   door: Google's signature, its expiry, the app's own address as the audience, and one of
   the two account names. With an account's setting empty, the routes answer 404.
9. **Google's keys are kept as long as Google says.** Google changes the keys it signs
   with, and [asks its readers](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token)
   to use the answer's `Cache-Control` header to know when to fetch them again. The API
   keeps them until then and no longer, and callers who arrive during a fetch share it. A
   token that does not name one of the two accounts never causes a fetch. One that names a
   key missing from the kept list is refused without a new one. When a fetch fails, its
   callers get a 503, nothing is kept, and the next caller fetches again. These are public
   keys and no data of the app's, so keeping them in memory does not go against the rule
   that a stored row owns its data.
10. **A job gets model access for the roles it was admitted with, and no other.** A role is
    a name with one agent CLI and one model. For each, admission takes the credential the
    workflow's owner chose (decision 16), or else picks one of theirs by the rule a launch
    uses when it names none. It checks that it serves the model, and stores the choice. If
    none fits, or more than one does and none is the default, the job is refused before a
    machine starts. A job that asks for another role, CLI or model is refused. If the owner
    removes the chosen credential, the role gets no other.
    - The model may have the name its CLI takes (`claude-opus-5-5`) or Harbor's
      (`anthropic/claude-opus-5-5`). The CLI is told its own name either way.
    - A list of the credential's models that could not be read does not say whether it serves
      the model. The answer is then `provider_unavailable`, a 503 that means ask again, and
      never `model_unavailable`. If the provider refused the credential itself, asking again
      does not help: that is `credential_unusable`.
    - A list that was asked for and is not stored yet, as right after a sign-in was saved,
      answers `models_unread`, also a 503, so that the service can tell the owner to press
      again in a minute.
    - Nothing tells the service that such a list is there now. A click made while it is read
      waits until the service next wakes for that owner.
    - An API key never leaves the app. The role gets a gateway key that serves its one model,
      and a repeated ask gets the same key while it is live. A key asked for late ends with
      the job's access.
    - A sign-in is handed over as its CLI reads it: a variable, or a file in the home folder.
      One the app can renew is renewed first when it would end before the job may.
    - A saved CLI proxy is handed over as other plugins get it (12-24, before that it was
      refused): a public one as its own address and key, a private one as the address of
      the app's relay and a grant for this job and the role's one model
      ([ADR-0040](adr-0040-cli-api-proxy.md)). The relay takes the grant until the job ends
      or its 16 days are over. The service cannot tell which kind a role runs on.
    - A disconnected repository ends model access, as it ends GitHub tokens: the job can no
      longer deliver its work.
    - A deleted workflow does not: the job may finish what it runs, but it cannot push.
    - A refusal has a code and fixed words, and never the name a person gave a credential.
11. **A renewed sign-in comes back through its provider.** Codex may renew its sign-in file,
    and that ends the saved one. The job sends the file back, until 16 days after admission
    and also after finish, since a cancelled job sends it late. An agent could have written
    that file, so the app takes only its refresh token, has OpenAI renew the saved sign-in
    with it, and saves OpenAI's answer. It does so only if the answer is for the same
    ChatGPT account and person as the saved sign-in, the owner has not replaced or removed
    that one, and the account is active. This renewal ends the job's copy, so a role asks
    for access again before its next run. For the other CLIs nothing is taken back.

    No database connection is held while OpenAI answers. The request first commits a claim
    on the sign-in in `credential_renewals`, and ends it with the commit that saves the
    answer, or as soon as nothing is to be saved. While a claim stands, or a launch or a
    model listing holds the sign-in's refresh lock, a second request gets 409
    `sign_in_busy` at once, and `Retry-After` says when to ask again: when the claim ends,
    or, with no claim, after the longest OpenAI may take. A claim whose process
    died runs out after `RENEWAL_CLAIM`: the longest OpenAI may take, plus the longest a
    request waits for a connection to save the answer with, plus OpenAI's time once more
    as a reserve for the steps around those two. The save takes that lock before
    anything else it may wait for, so a claim that runs out during the save lets nobody
    spend the old token. Whoever takes the lock to refresh or list, and finds a claim, lets
    it go at once, so the save does not wait for the rest of a launch. An answer that comes
    after another request took the claim over,
    or after a launch renewed the sign-in, is not saved.
12. **Ending a job, or removing the credential, ends its model keys, in two steps.** The
    commit that ends the job marks its keys ended, and from then on the job gets no other.
    The gateway still takes the old ones until its cleanup revokes them. That commit asks
    for the cleanup, which runs right after it, as for other runs, and tries again when the
    gateway doesn't answer. The cleanup also ends the keys of a job that
    nobody finished in its 16 days. A key can't be minted past the end: both take a lock on
    the job's row, and the app checks the job and the account again under it.
13. **Both callers can say that something changed, and no more than that.** Open pages
    read again when they hear a [live notice](../architectures/live-events.md). A notice
    holds ids only: a workflow, rounds of it, and whether one of the person's evals
    changed. The service names the person and the workflow, which must belong together,
    and rounds are refused without their workflow. A job names neither: both come from
    its admission, so an agent's machine cannot reach anyone else's pages. A job that
    has ended, or whose 16 days are over, is refused, and once its workflow is deleted a
    job can tell only of evals. Whoever may read the workflow hears of it and its rounds.
    The stream asks for that access again before each delivery, because that a workflow
    changed is itself private once sharing has ended. Evals reach their owner alone. A 204
    means the notice was committed; the app keeps no copy, so after any other answer it is
    the caller's to send again. These two routes ignore a field they do not know, where the
    others refuse it: a job keeps the version it started with for hours, and either side
    may be the newer one.
14. **A job reads one ended run, straight from the bucket.** When the service asks for a
    job, it may name a run of that workflow by its lane and folder. The app refuses the
    job if the workflow has no such run (`run_missing`) or the run has not ended
    (`run_not_ended`). A job that reads no run names none. The run is part of what the job
    was admitted for, so the same job with another run is refused. If the run goes on
    again later, it is still the job's, and `ended_at` in the answer is null.

    The answer lists the run's sessions, how many batches each has stored, and a Google
    token for [those batches](../architectures/trace-data.md#live-workflow-runs-sta-1139):

    | Token | What it opens | For how long | Called back sooner |
    | -- | -- | -- | -- |
    | A GitHub token (decision 6) | one repository, to read or to write | an hour | no; the app ends only those it keeps for itself |
    | The run's storage token | the objects in that run's `live/` folder, read by name; no listing, no writing, no other run | what the app's own token has left, an hour at most | no: nothing can end it |

    The storage token is the app's own token, which Google
    [narrows](https://cloud.google.com/iam/docs/downscoping-short-lived-credentials) to
    that folder. A job whose token ended hears 401 from the bucket and asks again. Since
    nothing ends the token, the app looks at its rows before it asks Google and again
    after the answer, as in decision 6: the job runs, its key fits, the account is active and
    the workflow is there. A deleted workflow's files are kept for 30 days
    ([ADR-0096](adr-0096-deleted-data-is-removed-on-a-date.md)), so a token given before the
    deletion reads that one run until it ends, within the hour. The service is told to stop
    the job at once.

    The rule Google gets holds the run's lane, a name a person chose. It is written there
    as quoted text. Without that, a lane with a quote mark in it, such as
    `x') || true || resource.name.startsWith('` or
    `x") || true || resource.name.startsWith("`, could add to the rule, and the app's own
    token opens every person's runs.

    The service may not ask for a run, even with a job's key: it reaches every owner, and
    it needs no steps itself. An app that keeps runs on its own disk answers 503
    (`no_bucket`).
15. **The app books a job's machine time itself, once.** The worker writes the job's line
    in the [usage books](../architectures/compute-usage-metering.md) when Google Batch
    first says that the job runs or has ended. Admission writes none. The line goes by the
    id of the Batch job, because Google's bill names the machine by it. Its rates are those
    of the day of admission, for the machine Google names: the type, its GPUs, the region,
    spot or standard, the boot disk and the external address. The job's status says what it
    got, and until it does, the job's own allocation policy says what was asked for. What
    the service said at admission is taken only where Google names nothing. A job of which
    Google names no machine at all has no line until it ends, and until then the balance
    doesn't count it. Where Google and the service differ, the worker logs both, once. A
    machine the price table doesn't have is on the line by Google's name, with no rate, and
    nobody is charged for it; of a GPU the app doesn't know, only the machine around it is
    priced. Admission refuses a Batch id that is on another launch's line, since this job's
    end would close that line and charge its owner. It also refuses every id that starts
    with `ge-`, as those of the app's own launchers do: the next phase of a trial has an id
    that can be known before its line is written. The worker learns of an end in two ways:
    Google's message about the job, and a check at every reconcile (5 minutes by default)
    of each job whose line is open or missing. The check goes by `booked_at` on the job's
    row, never by `ended_at`, since a job may have ended long before its line closes. An
    index holds only the jobs whose `booked_at` is empty, so the check reads the open jobs
    and not every job there ever was (2026-12-24). Both ask Google Batch for the job and
    take the times from its own history, since a message may be missing. One commit then
    closes the line, sets `booked_at`, writes the charge and ends the job. A line closes
    once, so a second message changes nothing. An older worker may close a line during a
    release and leave `booked_at` empty. The check then asks about that job once more and
    sets it.

    | How the job ends | Who pays | Who closes the line |
    | -- | -- | -- |
    | It finishes | the person | the message, or the check |
    | It fails, runs out of time or is cancelled | the person | the message, or the check |
    | Google loses its machine: [exit code](https://docs.cloud.google.com/batch/docs/troubleshooting) 50001, 50002, 50003 or 50006 | nobody is charged | the message, or the check |
    | Its machine never started | nobody is charged | the message, or the check |
    | Google refused to create it, or somebody deleted it | nobody is charged | the check, when Batch doesn't know the job and at least one interval has passed since its admission. A job with no line gets one first, for the machine it was admitted with, closed as never started |
    | Somebody called finish first | as above | as above: finish ends the access and writes no charge |
    | Nobody finished it in 16 days, and its line is still open | as above | the check; the access is over by then, the line is not |

    A job is charged from when Google began billing its machine, or from when Batch says it ran
    if Google does not say (STA-1559).
    When the history has no start, the one the worker wrote while the job ran is taken. When
    it has no end, the job's last update is taken, so hours in which the worker was down are
    not charged. When Google doesn't answer, nothing is closed. The message comes again, and
    so does the check. The rule for who pays is the app's own for every machine
    (`packages/ge-core/src/ge_core/metering/payer.py`).

16. **The owner's saved choice comes first, and is never replaced silently.** The owner of a
    workflow may choose one of their saved sign-ins, keys or CLI proxies for a role and CLI. The
    first of these that exists decides:

    | Order | The choice for | Who saves it |
    | -- | -- | -- |
    | 1 | this one eval | the owner, on the form that starts it (STA-1399), for any of its roles |
    | 2 | the lane whose settings the job runs with | the owner, for the roles `planner` and `builder` |
    | 3 | the whole workflow | the owner, for the same roles |
    | 4 | all their workflows, picked under Settings, Plugins | the owner, once for `planner` and `builder` and once for each role of an eval |
    | 5 | none saved | the default, or the only one that fits; else the job is refused |

    A pick under Settings, Plugins (line 4) counts only when it is for the job's CLI. An
    eval's builder goes by the pick for evals, and without one by the pick for refinements.
    Its solver has no pick of its own and goes by the builder's, as on the eval form. The app
    knows an eval's job because it neither has a planner nor may push.

    That pick also names an agent. For a round whose lane and workflow name no CLI, model or
    effort, the service can ask `POST /workflows/{id}/agent` for all three. The answer names
    no credential and doesn't say whether the picked one still works; admission does.

    The two entries, `workflow-refinement` and `eval-creator`, also say who may use them:
    each set to Off, Admins only or Everyone by an admin and at Admins only until one does.
    A job with roles is refused (`plugin_off`) when the workflow's owner is left out. Both
    looks of an admission check it, so switching off stops new jobs, and a job already
    admitted goes on to its end. A job with no role runs no agent and is not checked. A
    person's jobs run on their own pick at every level, never on an admin's.

    The workflow's pages ask the same switch (`GET /analyses/launch-options`) and draw nothing
    that starts a job for an owner it leaves out, except the way to turn off a lane that is on.
    The routes behind those buttons have no check of their own. A page opened earlier, or one
    whose read of the switch failed, still draws them, and admission refuses what they start.

    The eval form picks one eval's choices. Its start takes each role's `credential_id` out of
    the request, refuses one that the owner can't spend on that CLI, keeps the rest under the
    eval's id before the service is asked, and sends the service no credential. They stay
    whatever it answers, since an eval of that id may already be there. A refused form's picks
    are read by nobody: only that eval's job asks for them.

    Retry team build (STA-1895) takes optional credential IDs for the roles on the
    retry form. The service fixes each role's CLI. The app locks the owner's workflow
    and reads the choices under that workflow and request UUID before writing.
    On the first submission of an offered retry, it checks the explicit choices
    and commits them before asking the service to start. A row with empty lane,
    role and CLI and no credential reserves the set even when every role uses
    defaults. Admission matches a named role and CLI, so it ignores that row.
    The ordinary eval start returns 409 before changing a marked request.

    A repeat with the same explicit choices leaves the rows untouched, even after
    revocation. Deleting a key leaves a null credential. Any non-null ID for that
    role and CLI then matches for recovery without replacing the missing key.
    Adding or clearing a pick or changing an existing ID or CLI returns 409.
    A refused form gives no CLIs. The app checks any reservation by role and
    credential ID without writing, so the service can still return an existing child.

    Resume mapping and Resume map and build (STA-1898) keep the picks for the resume form's
    roles the same way when the form offers Resume. When it refuses, the app neither checks
    nor writes a choice: it passes the request on, and an existing child keeps the choices
    saved with it.

    A choice is for one CLI, so a lane that is switched to another CLI does not use it. If the
    chosen credential was removed, the job is refused (`choice_removed`), and so it is when it
    expired or can't run the CLI (`choice_unusable`). The search does not go on to the next
    line: the job would then spend on an account nobody chose. For the same reason a choice
    outlives the credential's row, with nothing in it.

    `GET` and `PUT /refinement/workflows/{id}/credentials` read, save and clear the choices for
    a workflow or a lane, for its owner alone. A person it is shared with, and an admin, get
    the 404 of a workflow that is not there, since a credential's name is its owner's. The
    owner reads which chosen one was removed. Saving takes only a credential of theirs that
    could run the CLI now, and answers the same for another person's as for one that does not
    exist. A new choice counts from the next job; a running job keeps what it was admitted with.
    The same answer has the owner's picks under Settings, Plugins (`picks`): for each role of a
    refinement and of an eval, its picks in the order an admission takes them.

    Claude Code and Codex accept explicit cross-provider API keys for workflows, lanes
    and evals when `cheaperinference_byok_enabled` is on, the gateway lifecycle exists
    and the gateway supports the pair (STA-1758). Defaults stay unchanged. With routing
    off, saved cross-provider choices and picks show `choice_unusable` unless removed.
    Antigravity keeps its own sign-ins and proxies. Each credential names its provider.

    In Loop settings, picking a model under a credential queues that credential for
    Planner and Builder after the model and any effort change (STA-1759). A refusal
    stops the remaining writes in that batch and leaves earlier saves in place.
    If either role has a saved choice (including an inherited one) and the effective
    credential IDs differ, both roles keep their credentials.
    For split roles and Refine, the picker asks for a sign-in or key when a role
    has no matching offer. Refine uses the saved credentials for both roles.
    An eval pairs the selected credential with the model for that role in the form.
    A built-in or custom model drops the pair and restores the manual choice or fallback.
    If the paired credential disappears, the form holds it as Unavailable and the start
    stays off until another is chosen, rather than falling back to the manual choice
    (STA-1921). A shared Solver follows Builder's choice.
    Changing the eval credential keeps the model and effort.
    Split settings, Refine and Eval warn when a role's complete list lacks the model.
    The warning leaves admission to the server.

    The settings page shows the choice under the agent, for the CLI that level's agent runs.
    Where neither level has saved an agent, it shows the one picked under Settings, Plugins.
    The service's records name a CLI as it does itself (`claude`, `codex`, `agy`), so the page
    maps each to the app's name, and draws nothing for one it can't name.

    The read-only **CLI proxy / API keys** line links to the viewer's Workflow refinement
    pick in Plugins (STA-1646). It shows the choice at step 4, before admission applies the
    order above. [Trace data](../architectures/trace-data.md) covers visibility on each list.

17. **A job opens the team database itself.** A workflow's owner may save one Postgres
    connection for the workflow, and another for any of its lanes, from `Loop settings → Database`
    or `Settings → Databases`, even before the refinement service is configured. `GET /refinement/databases`
    lists all saved connections across workflows the caller owns (with workflow name and active
    Tailscale key label, never passwords, excluding shared and other users' workflows even for
    admins), while saves and removals reuse `/refinement/workflows/{id}/database`. A job asks for it and gets
    its lane's, or the workflow's when that lane has none. For a job admitted with a run, the
    run's own lane decides: the round's says which settings apply, and the rows belong to the
    run. A job without a run, such as a build's or an eval's, goes by its round's lane, and
    gets the workflow's connection when the round has no lane either. A job names no run, lane
    or workflow when it asks, so it cannot ask for another's.

    `no_database` is a plain answer and not an error: the round goes on without a database.
    The service is told nothing about it, at admission or later. A flag there would be a
    second copy of what the job is told anyway, and could be out of date when the job asks.

    The answer holds the password and, for a machine on the owner's Tailscale network, the
    saved auth key ([ADR-0040](adr-0040-cli-api-proxy.md)). The app holds no database
    connection while the vault answers, and looks at its rows again afterwards, as in
    decision 6. If another connection is saved by then, the job hears `database_changed`
    and may ask again. The service may not ask, even with a job's key.

    | The address | How it is reached | What proves the server |
    | -- | -- | -- |
    | A public name | TLS, always; a server without it is refused | a certificate for that name, signed by a public CA or by the one the owner pasted |
    | A name ending in `.ts.net` | the owner's Tailscale network, with their saved key | the network, which knows the machine by that name |

    The app logs in once before it keeps a connection. It looks a public name up once,
    refuses it unless every address is a public one, and connects to those addresses. A
    closed port, silence and a server that isn't Postgres get the same sentence, so the
    words don't tell these three apart. The time an answer takes still can. A server whose
    TLS is older than 1.2, or that wants Kerberos or OAuth and no password, gets the same
    sentence. No TLS, a certificate that does not fit and a refused login have a sentence
    each. The one for a login names every cause, since the driver does not say which it was
    and the server writes in its own language. None holds the server's words, the address
    or the login.

    A public name requires a nonempty password on every save (STA-1854). For a
    `.ts.net` name with a saved Tailscale key, an omitted or empty password asks
    Postgres to accept the login without a password. The app sets `require_auth=none`
    for that check so libpq cannot use a password from its environment or a file.
    The vault and the job receive an empty string in this case. A manual save never
    reuses a previous password. No password comes back to a page. Anyone the workflow
    is shared with sees only that there is a database.

    [STA-1909](https://linear.app/standard-environments/issue/STA-1909) adds an explicit
    **Copy a saved database** action on both forms. A signed-in browser sends POST to
    the destination's database route with the source workflow, exact lane (empty for
    the default) and listed save time. The caller must own both workflows. The source
    and destination must differ, and neither lane can be undergoing deletion.
    The app verifies the stored connection intact, then rechecks ownership, lanes,
    the source snapshot and any Tailscale key before saving. A different saved
    connection or a change in its presence at the destination returns 409.
    A fresh vault entry lets either connection change or disappear independently.
    The Tailscale key stays shared by ID. A failed fetch or HTTP 502, 503 or 504
    leaves the outcome uncertain, so both forms direct the owner to check
    Settings → Databases.

18. **The first plan fixes the round’s Linear references** ([STA-1667](https://linear.app/standard-environments/issue/STA-1667)).
    On `POST /jobs` the service can supply `linear_targets` to identify an initial
    planning request. The job must have just the planner role and no push permission.
    A lane or custom plan names an ended run in the same lane. A master names
    no run and uses the empty lane.

    The winning round keeps the planner job ID and the exact list, including order
    and duplicates. Omission differs from an empty list. Null is invalid. A retry
    must match the original submission, even when two requests race to start the
    round. Revisions and other jobs omit the field. Older rounds cannot acquire a list.

    With the field present, the app records the owner’s usable Linear selection
    as described in [Vaulting](../architectures/oidc-byok-vaulting.md#service-credentials-sta-1644).
    Without one, planning continues. The admission reply still describes the job
    and its repository pin. The list alone cannot prove who chose it and grants
    no Linear access.

19. **The app calls Linear for a running job** ([STA-1757](https://linear.app/standard-environments/issue/STA-1757)).
    The service is trusted to submit the initial list. The app checks agreement
    with that list. It cannot tell who originally edited the references.
    A job sends its Google identity, its own key and three JSON fields.
    `operation` is `read` or `report`. `slot` counts from one, including repeats.
    `targets_sha256` is the lowercase SHA-256 hex digest of the ordered array
    encoded as UTF-8 JSON with no extra whitespace and no ASCII escaping of
    non-ASCII text. The app takes the issue from that position in its own copy.

    A lane, custom or master round needs a first planner ID and a nonempty list.
    The caller must be a planner without push permission or a builder with it,
    each as the job's sole role. The workflow must still belong to the active
    owner and Workflow refinement must allow that owner. For this operation
    the current lane override or workflow default must
    still match the connected source, repository ID and folder.
    The app checks these facts and the [selected key](adr-0103-plugin-service-credential-choices.md)
    before vault access, before provider calls and before returning results.

    The app accepts an uppercase issue identifier such as `EX-2` or an HTTPS issue URL
    under `linear.app/<workspace>/issue/EX-2` with an optional title slug
    and no query string or fragment.
    It parses the URL locally. It checks the returned identifier and issue URL,
    including the workspace for a URL input, and rejects archived or trashed issues.
    A read returns the identifier, title, state name, description and comment bodies.
    The app follows comment cursors by issue UUID and scrubs the text. It rejects
    partial GraphQL errors. A job can repeat text it receives.

    A report requests a fixed automated comment that planning or building started.
    The app addresses the top-level comment to the resolved issue UUID and sets
    `doNotSubscribeToIssue`. Before sending, it reserves the round, issue UUID and
    phase with a create-only write in the [workflow store](../architectures/trace-data.md).
    This covers retries, revisions of the same phase and duplicate slots.
    A confirmed post returns `posted`. A later request that finds confirmation
    returns `duplicate`. A reservation without confirmation returns `unknown`.
    If the final access check fails before dispatch, the app tries to release
    its reservation so a later authorized request can send the comment.
    A crash or failed cleanup can prevent delivery. Once dispatch starts,
    the app keeps the reservation even if Linear refuses the comment or the
    caller disconnects. A loss of access cannot recall a comment already sent.

20. **An eval job asks the app to verify its selected ended runs** ([STA-1877](https://linear.app/standard-environments/issue/STA-1877)).
    `POST /jobs/{id}/eval-inputs` is job-only, requires the job's key, and
    returns `Cache-Control: no-store`. It derives `owner_id` and `workflow_id`
    strictly from the admitted job via `working_job`, locks the owned workflow
    `FOR SHARE`, requires a read-only eval role (`builder` in the admitted
    roles and `plugin_of(roles, may_write) == EVAL_PLUGIN`), and checks open
    lane removals (`409 lane_deleting`, lane-scoped for a lane job and
    workflow-wide for a lane-less master job). The caller submits a nonempty
    strict list of distinct `(run_id, lane, folder)` selectors; a lane job may
    select only its admitted lane, and a lane-less master job may select runs
    of one common lane (`403 no-access` otherwise). Each selector must match an
    ended `TraceRun` belonging to the workflow itself (`source_workflow_id IS
    NULL`) by exact UUID, lane and folder (`409 run_missing` or `409
    run_not_ended`, with no partial results). The response returns `owner_id`,
    `workflow_id`, each run's exact UUID, lane, folder, UTC `started_at` and
    `ended_at`, and seven nullable historical fields (`work_repository_id`,
    `work_repo`, `initial_checkout`, `captured_at`, `board_snapshot_ref`,
    `sanitized_state_pack_id`, `sanitized_state_pack_revision`), read from the
    nullable `trace_runs.eval_inputs` JSONB column and returning `null` for any
    field not explicitly recorded on the run rather than inferring it from URLs,
    traces, job rows, linked repository HEAD, or live databases.

    The workflow owner may bind or clear a verified sanitized State Pack on an
    ended, non-collected run via
    `PUT /refinement/workflows/{workflow_id}/runs/{run_id}/eval-inputs`
    (browser session or personal API key with push access, returning
    `Cache-Control: no-store`, [STA-2130](https://linear.app/standard-environments/issue/STA-2130)).
    Before writing `trace_runs.eval_inputs`, the app verifies ownership, ended
    run state, and absence of open lane removals; releases its DB connection
    before fetching the owner's State Pack manifest from the refinement
    service; confirms `privacy.sanitized` is true (not `local_only`) with a
    valid 64-hex manifest `revision`, `repo.work_repo`, 40-hex `repo.base_sha`,
    and timezone-aware `captured_at`; and re-checks the run in DB while
    resolving `work_repository_id` authoritatively from the owner's connected
    `repo_sources` row matching `work_repo` (`409` if disconnected;
    client-supplied repository IDs are never accepted), pinning both
    `sanitized_state_pack_id` and `sanitized_state_pack_revision`. Passing
    `state_pack_id: null` clears the pack binding.

21. **An owner reads one refinement's logs** ([STA-1944](https://linear.app/standard-environments/issue/STA-1944)).
    `GET /refinement/workflows/{workflow_id}/refinement-logs` takes a browser session
    belonging to the workflow's owner. It rejects API keys and treats another owner's
    workflow as missing. Its upstream claim names that workflow and permits the owner to
    act. [Trace data](../architectures/trace-data.md#routes-and-access) describes the selectors,
    response and errors. [ADR-0108](adr-0108-workflow-lane-deletion.md) describes lane removal.
    The page requests a snapshot when the owner opens Logs, chooses Refresh or
    retries a failed read. Live status updates do not request logs.

22. **A running planner or builder has a route for MCP calls** ([STA-2051](https://linear.app/standard-environments/issue/STA-2051)).
    The relay passes `POST /jobs/{id}/mcp` on, but this repository has no handler for it.
    The API answers 404 unless a build adds one.

    A handler takes calls from jobs alone and asks `live_refinement_job` on each one.
    That check needs the job's own key. It refuses a job that ended or is out of time, an
    owner whose account is not active or whom Workflow refinement leaves out, and a
    workflow that was deleted or is no longer the owner's. The repository must be
    connected, and the lane's or workflow's link must still name the round's repository
    and folder. The job's sole role must be a planner without push permission or a
    builder with it, so an eval job is refused. Decision 19 makes the same check and then
    asks for the round's Linear key, which this route does not need.
    The check locks the workflow until its database session ends, so a handler ends
    that session before it calls a server.

    On this route alone the relay also forwards `Accept` and every header whose name
    starts with `Mcp-`. It passes the answer on as it arrives. The call itself may have
    256 KB, as in decision 8. The relay takes only POST and sends no `Mcp-` header back,
    so a handler must work without an MCP session.

    On 2027-01-01 the principal agreed what the route may open for Linear
    ([STA-2048](https://linear.app/standard-environments/issue/STA-2048)):

    | Job | Linear tools it may be given |
    | -- | -- |
    | Planner | read everything the owner's Linear account can; `CreateIssue`, `UpdateIssue`, `PostComment` |
    | Builder | the same reads, no writes |
    | Eval job | none |

    Tools that merge or run automations stay blocked, and the setting starts at Off.
    Nothing in this repository enforces the tool limits or has that setting yet. A build
    that serves Linear here has to enforce them. The risk is TM-40 in the
    [threat model](../architectures/security-threat-model.md).

## Alternatives considered

- **A Google account for each job.** Google would tell jobs apart, but the service would
  need the right to make accounts and grant them roles, which is far more than it has.
- **Trust the shared account alone.** A job works on files an agent wrote. One that was
  taken over could ask for a token to any other person's repository.
- **Let only the service ask for tokens, and pass them on.** A job can outlast an hour, so
  the service would need a way into a running machine.
- **Pass a run's steps through the app, or sign a link for each batch.** A run is
  stored as many small files. Through the app, each would cross the web server on its way
  to a job that is already in Google's network. The links together open as much as the one
  token, and all have to be made again when they end.
- **Let the jobs' Google account read the bucket.** All jobs share it, so each job could
  read every person's runs.
- **Delete a choice together with its credential.** The next job would run on the default
  without a word.
- **One choice for a role, whatever its CLI.** A lane switched to another CLI would be
  refused, and switched back it would have lost its choice.
- **Send the database's rows through the app.** The app would have to run the job's queries
  on a person's own server, and keep a connection open for as long as they take.
- **Give a job a Linear key or token for MCP.** An agent could send it out, and a personal
  key would go on working after the job.
- **One token at admission.** It would end during a long job, and every job would hold the
  right to push, also while it only reads.

## Consequences

- Until the job is ended, or 16 days have passed, it counts as running, and its key
  can get tokens and model access while the account is active and the repository connected.
- A job's end does not depend on the service: the worker ends it also while the service is
  down. The service should still call finish for a job that Google refused to create, or
  its access stays open until the worker's next check.
- The worker finds a job in the project of its own Batch settings. If the service creates
  its jobs in another project, the check takes every one of them for deleted and ends it.
- A second job on the same Batch job is refused, since one line would stand for both.
- An empty balance stops the next job, never one that runs.
- A sign-in in a job's machine is the person's own, and the agent beside it can reach the
  internet. That risk is TM-40 in the
  [threat model](../architectures/security-threat-model.md). For those whom the switch in
  decision 16 lets in, the principal accepted it on 2026-12-24 for a person's own sign-in, and
  on 2026-12-25 for the key and address of their own public CLI proxy, which a job holds in the
  same way.
- If a machine dies after its CLI renewed a sign-in and before the job sent it back, the
  owner has to sign in again. The same goes for an app process that dies after OpenAI
  renewed one and before it is saved.
- Two roles that run at once on one codex sign-in can break each other. Codex renews its
  sign-in when the token ends within five minutes, and after a 401 from OpenAI
  ([version 0.159.2](https://github.com/openai/codex/blob/rust-v0.159.2/codex-rs/login/src/auth/manager.rs)).
  A sign-in made to last through the run rules out the first and not the second. After a
  renewal the other role's refresh token no longer works.
- Nothing limits what a job may spend on the owner's own provider account while it has
  access.
- A job that ends may still read its run with a token it already has, for an hour at most.
- The app does not check what the saved login may do, so an owner should save one that can
  only read. A job keeps what it was given: removing the connection stops the next ask, and
  only changing the login on the server ends one that was handed out.
- A job looks a public name up again by itself. What holds it to the same server is the
  certificate, not the app's check of the address.
- A Tailscale key that a saved connection uses cannot be removed. The refusal names the
  workflows.
- Google does not check the app's own token when it narrows it. If that token were no
  longer good, the job would hear so from the bucket, not from the app.
- Add a job route to the relay, `web/src/proxy.ts`, `web/src/lib/proxy-matcher.ts`
  and the table in decision 5 so the session middleware lets it through.
- GitHub is asked during the request, so a job cannot start while GitHub is down. The
  service gets a 502 and may ask again.
