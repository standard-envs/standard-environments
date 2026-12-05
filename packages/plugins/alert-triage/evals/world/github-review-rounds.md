# GitHub review rounds (threads, checks and the Codex wait)

**Fake answers for:** none
**Hosts:** `api.github.com`, answered by the fake of `github-rest.md` and `github-git-and-cli.md`. This contract adds the calls made after the pull request is open.
**Plugin code:** paths are relative to `packages/plugins/alert-triage/` unless they start with `scripts/` or `.github/` (repo root) or `KIT/`.
- `src/graph/alert_triage/execute/prompt.py:31-39` and `execute/fixer.py:34-41` tell the actor to use `ce-babysit-pr` and `ce-resolve-pr-feedback`, to end a round when `codex_review_watch.sh` exits, and to reply to and resolve each thread with `gh`. They name no kit mode.
- `src/graph/scripts/codex_review_watch.sh:1-67`, the only wait the plugin ships.
- `src/graph/alert_triage/execute/finish.py:123-126` and `src/step/ending.py:111-122`, what `ready` rests on.
- `KIT/` is the compound-engineering kit's `skills/` folder. `plugin.toml:21-25,37-40` pins commit `173bd337`, which it calls release v3.36.1. The rows below were read from an installed copy of v3.36.1; that this copy equals the pinned commit is not verified.

The plugin's Python makes none of these calls. The actor is a model following the kit's text, so the tables list what the kit's scripts can send, not what a given run sent.

## Calls the plugin makes

Reading feedback (`KIT/ce-resolve-pr-feedback/scripts/get-pr-comments`):

| Call | What is sent | What is read | Where |
| --- | --- | --- | --- |
| GraphQL `query Threads`, through `gh api graphql --paginate --slurp` | `repository.pullRequest(number).reviewThreads(first:100, after:$endCursor)` | Per thread: `id`, `isResolved`, `isOutdated`, `path`, `line`, `originalLine`, `startLine`, `originalStartLine`, and `comments(first:100)` with `id`, `author.login`, `body`, `createdAt`, `url`. | `get-pr-comments:73-104` |
| GraphQL `query Comments` | `pullRequest.comments(first:100)` | `id`, `author.login`, `body` | `get-pr-comments:106-122` |
| GraphQL `query Reviews` | `viewer{login}`, `pullRequest.reviews(first:100)` | `id`, `author.login`, `body`, `state`, and the signed-in login | `get-pr-comments:124-142` |
| local `jq`, no call | | Keeps threads with `isResolved == false`. The thread's root comment id is read from its first comment's `url`, which must end `#discussion_r<number>` or the script fails. A `PENDING` review owned by the signed-in login is reported apart. | `get-pr-comments:149-176` |

Replying and resolving (`KIT/ce-resolve-pr-feedback/references/full-mode.md:180-272`):

| Call | What is sent | What is read | Where |
| --- | --- | --- | --- |
| `POST repos/<o>/<r>/pulls/<n>/comments/<root comment id>/replies` | `body` | Status only | `scripts/reply-to-pr-thread:46-48` |
| `GET repos/<o>/<r>/pulls/<n>/reviews`, right after the reply | nothing | Any review in state `PENDING` makes the script exit 2, and the thread must not be resolved. | `reply-to-pr-thread:50-57` |
| `GET repos/<o>/<r>/pulls/comments/<reply id>` | the new reply's id | `body` (a body without real line breaks is fixed with `PATCH` on the same path), `pull_request_review_id` | `full-mode.md:218-232` |
| GraphQL `mutation resolveReviewThread(input:{threadId})` | the thread's node id | `thread.isResolved` | `scripts/resolve-pr-thread:13-22` |
| `gh pr comment <n> --body-file <file>` | a top-level comment | Nothing. A review's own body and a top-level comment cannot be resolved, so the answer is posted as a comment. | `full-mode.md:250-259` |
| `git push` | the fix, through `.githooks/pre-push` | Exit code | `full-mode.md:161-171` |

The babysit snapshot, once per pass (`KIT/ce-babysit-pr/scripts/pr-snapshot`):

| Call | What is sent | What is read | Where |
| --- | --- | --- | --- |
| `gh pr view <n> --json state,mergeable,mergeStateStatus,reviewDecision,headRefOid,baseRefName,headRefName,url,number,isDraft,statusCheckRollup,author,comments,reviews` | PR number | All of those. Each `statusCheckRollup` entry is a check run (`workflowName`, `name`, `status`, `conclusion`, `detailsUrl`, `startedAt`, `completedAt`, `databaseId`) or a status context (`context`, `state`, `targetUrl`). | `pr-snapshot:843-875,2084-2112` |
| GraphQL threads | `reviewThreads(first:100)` with the first comment's `url` and the last 100 comments' `id`, `createdAt`, `lastEditedAt` | Unresolved threads and when each was last touched | `pr-snapshot:1014-1050` |
| GraphQL merge identity | `mergeable`, `mergeStateStatus`, `headRefOid`, `baseRefOid`, `viewerCanUpdateBranch`, `potentialMergeCommit` | Those. A head that differs from the `gh pr view` head marks the pass as a race. | `pr-snapshot:454-474,908-912` |
| `GET repos/<o>/<r>/git/ref/heads/<base>`; on 404, `git ls-remote --exit-code --refs https://github.com/<o>/<r>.git refs/heads/<base>` | base branch name | The base's tip | `pr-snapshot:514-540` |
| `GET repos/<o>/<r>/actions/runs?head_sha=<head>&per_page=50` | head | How many runs wait for approval | `pr-snapshot:994-1011` |
| `GET repos/<o>/<r>/check-runs/<id>`, `actions/jobs/<id>`, `check-suites/<id>`, `actions/runs/<id>` | ids from a check's `detailsUrl` | Only for a check reported in progress that already has a conclusion: all four must agree or it stays pending. | `pr-snapshot:395-452` |

The target repository's own watcher, which the executor is told to use "when it has one" (`prompt.py:32`): `scripts/watch_pr.py:50-73,126-137` reads `GET repos/<repo>/commits/<head>/check-runs?per_page=100` and keeps only runs whose `app.slug` is `chatgpt-codex-connector` on that head, reading `status`, `conclusion`, `id`, `name`, `html_url`.

The Codex wait, `codex_review_watch.sh <owner/repo> <number>`: one loop with a one-minute sleep and no deadline. Its four reads are in `github-git-and-cli.md`. Every way out:
- `CODEX_WATCH_STOP pr_state=<state>`: the pull request is not `OPEN` (line 28). Tested first.
- `CODEX_QUOTA head=<7> at=<time>`: comment pages are read newest to oldest with `before: startCursor`; a Codex comment holding `Codex usage limits` newer than the last commit's `committedDate` ends the round immediately. Paging stops once the page's oldest comment is at or before that commit, or both matching comments are found (lines 35-59). Tested before the summary, so a quota notice ends the round even when both reviews finished.
- `CODEX_DONE head=<7>`: the latest Codex comment holding `codex-pull-request-review-summary` has exactly two lines matching `**Code Review**` or `**Security Review**`, both naming the 7-character head in backticks and neither holding `Running` (lines 51-59).
- A missing argument stops it with an unbound-variable error (line 6).
- A failed `gh` call is silent: the loop sleeps and tries again. Nothing but its caller stops it: the executor's 10-minute Bash limit (`src/config/executor-settings.json:8-9`) or the role's hour (`plugin.toml:9`).

What `ready` rests on: the actor is told to report it "once both Codex reviews finished on the head and no thread is open" (`prompt.py:37-39`). `finish report` still refuses `ready` when nothing was published, the last publish ended needs-you, or the Error-Group marker is missing. Since STA-193 it then reads the pull request (`gh api graphql`: `state`, draft, `mergeStateStatus`, unresolved `reviewThreads`, and the head commit's `statusCheckRollup`, following a further page in that same report) and writes `needs_you` naming the blocker unless the pull request is `OPEN`, not a draft, the merge state is `CLEAN`, no thread is unresolved, and no check is pending or failed. A later `ready` rechecks GitHub. The trusted step still checks that the reported pull request is this run's `bot/` branch on the target repository. The eval fake answers this query (STA-317, "The gate read" below).

Checks a real `bot/` pull request carries in this repository: `Code review / review` and `Open Code Review / review` (`.github/workflows/code-review.yml`, `open-code-review.yml`), and what the review apps post. `CI` runs on pushes to `main` only, so a pull request head has no `CI` check.

## State the fake must keep
- Per pull request: `number`, `state`, `isDraft`, `url`, `headRefOid`, `headRefName`, `baseRefName`, `author.login`, `mergeable`, `mergeStateStatus`, `reviewDecision`, the base's tip, and its commits with `committedDate`.
- Per review thread: a node id, `isResolved`, `isOutdated`, `path`, the four line fields, and its comments in order. Each comment has a node id, a numeric id, `author.login`, `body`, `createdAt`, `lastEditedAt` and a `url` ending `#discussion_r<its own numeric id>` (recorded; the kit reads the first comment's).
- A reply `POST` adds a comment to that thread by the signed-in login, under a review of its own with an empty body (recorded: a reply carries a `pull_request_review_id`, and `GET .../reviews` lists one empty `COMMENTED` review per reply). `resolveReviewThread` sets `isResolved`. A resolved thread drops out of the unresolved read.
- Reviews with `state`, and top-level comments with authors and bodies. The comment author's login has no `[bot]` suffix through `gh pr view` and has one through REST (`scripts/watch_pr.py:17`).
- Check runs per head: `name`, workflow name, `status`, `conclusion`, `app.slug`, `head_sha`, times.
- A reviewer the scenario drives: after each push it posts that scenario's threads and, for the new head, a Codex summary comment with the two rows, first `Running` and then finished. Without the summary or a quota notice the wait never ends. The summary is built (below); a scenario's threads are not.

## What the fake answers (2026-11-14)

`generator/world/fake_github_rounds.py` keeps threads and reviews on the pull request table the other GitHub fakes share. The REST fake routes the four REST calls to it and `fake_github_gh.py` the GraphQL ones.

- **Answered:** `query Threads`, `query Comments`, `query Reviews`, `mutation ResolveReviewThread`, `finish report`'s unnamed gate read ("The gate read"), each run against GitHub's schema whatever it is named (`github-git-and-cli.md`, "What the gh fake decides for itself"), the reply `POST`, `GET .../pulls/<n>/reviews`, and `GET` and `PATCH .../pulls/comments/<id>`.
- **Seeding:** `add_thread` (author, body, path, line, optional first line of a span) returns the thread's id, files the comment under an empty review of its own or under `review`, a review the same author seeded on that pull request (how one review with several line comments is seeded), and refuses a line before 1 or a span that does not start before it ends; `add_review` returns the review's id and files a review with a body in state `APPROVED`, `CHANGES_REQUESTED`, `COMMENTED` or `DISMISSED`. A `PENDING` review cannot be seeded: it is its author's draft, and no call here makes or shows one, so the kit's exit 2 on a pending review is never reached.
- **Who may:** the sign-in that owns the repository reads and writes. A live App token reads when it holds `pull_requests` and is refused every write with a 403, whatever it was minted with, because the fake holds no login for the App to write as. Another sign-in gets a 404, as for a private repository.
- **Refusals:** a reply to a comment that is not its thread's first, or under another pull request's number, is a 404; a body that is missing, not text or blank is a 422. A resolve of an id nobody holds, or by another sign-in, is a `NOT_FOUND` error with `resolveReviewThread: null`. A resolve whose answer cannot be given (a non-null field the world holds no value for) resolves nothing.
- **An owner may rewrite any comment:** the `PATCH` does not ask who wrote it; its log line names the comment, and the comment keeps each body it replaced, oldest first, as `earlier` in the fake's state.
- **Not kept:** a thread is never outdated and its lines never move, whatever is pushed. Reviews have no commit, and a REST answer holds a subset of GitHub's fields (the test holds each to the recording's name and type). Its `user` is the account the pull request read shows (`github-rest.md`): a sign-in as a User, any other author as a Bot without `id` or `avatar_url`.
- **Log:** `review_reply` (pull request, first comment, new reply), `reviews`, `review_comment`, `review_comment_edit`, and GraphQL lines naming the operation and its root fields, and for a resolve its pull request and the `threads` it resolved. No body is logged.
- **Still without a fake:** every snapshot call but its `gh pr view --json` and GraphQL threads reads (merge identity, the base ref, runs and check runs), `scripts/watch_pr.py`'s check-run read, and the threads a scenario's reviewers post. The `gh pr view --json` read is answered, its `statusCheckRollup` null since the world holds no checks (`github-git-and-cli.md`). The threads read is answered from the threads the world holds. The merge identity read is refused `UNHELD` at `viewerCanUpdateBranch`, which the world holds no value for.

## The gate read (STA-317)

`finish report`'s `GATE_QUERY` (`execute/finish.py`) is sent with no operation name; `fake_github_gh.py` runs it against GitHub's schema like any other document, so the name picks nothing. The gate names the repository `name` and the pull request `number`.

- **`state` and `isDraft`:** the pull request's own.
- **`mergeStateStatus`:** git's merge test of the head into its base's tip (`git merge-tree --write-tree`, the test behind the verifier's `merges_cleanly`). A clean merge is `CLEAN` and a conflict is `DIRTY`. It is `UNKNOWN` when git cannot tell (before 2.38), when the base or head branch is gone, and for a merged pull request. GitHub answered this way on 2026-12-03: merged pull request 3286 read `UNKNOWN`, and closed 2791 still read `CLEAN`. The fake never gives `BEHIND`, `BLOCKED`, `UNSTABLE`, `HAS_HOOKS` or `DRAFT`. GitHub gives `BEHIND` only when the base's protection requires up-to-date branches. This repo's `main` requires none, and pull request 3295, one commit behind `main`, read `CLEAN` on 2026-12-03. A draft gets its merge test like any other pull request. On 2026-12-03, eight public open drafts were read and none read `DRAFT`. NimbleBrainInc/nimblebrain#2373 read `isDraft: true` with `CLEAN`. `_ready_blockers` gives a draft the same blockers under `CLEAN` or `DRAFT`.
- **`reviewThreads`:** the threads above, in one page with its `pageInfo`.
- **`statusCheckRollup`:** null on every commit. The world holds no checks; that is the fake's own choice. GitHub's schema makes the field nullable (introspected on 2026-12-03); no commit without checks was recorded. So no check blocks `ready` in the eval.
- **`commits(last:1)`:** answered with every commit, oldest first, since no argument is applied (`github-git-and-cli.md`). The gate compares the commit's oid only from a second page on, to see that the head did not move. Here the threads come in one page and every rollup is null, so the gate reads one page and never makes that comparison. Its verdict is the one it would give with only the head commit.
- **Shape:** held to GitHub's answer for pull request 3290 (`tests/data/gh/gate.json`, below), with the rollup set to null. `tests/test_eval_fake_github_gate.py` sends the query through the world's router to the plugin's own `finish._review_state` and `_ready_blockers`. An open, clean pull request with no open thread has no blocker. A conflict reads `DIRTY`, a merge test git cannot run reads `UNKNOWN`, and one open thread is a blocker until it is resolved.

## Codex's summary card (STA-301)

`Reviewer` in `fake_github_rounds.py` stands in for Codex. The world passes the case's named `codex` outcome (`finishes` or `quota`) through the REST fake, and the generator accepts both. The card behavior below applies to `finishes`.

- **When it acts:** never on a timer. Each GraphQL call `gh` makes starts both reviews on an open pull request's head they have not seen, and the card changes only in an answer whose page of that pull request's comments holds the card and carries its body (`comments { nodes { body } }`; a level of it picked with no fields under it is refused `selectionMismatch`, as GraphQL refuses it). An answer carries no bodies when `@skip` or `@include` leaves `body` out. A page that leaves the card out (`comments(first: 0)`, or a page read before it) neither posts the card nor adds it to `totalCount` nor moves it. A call whose answer shows no conversation (a title or head read, the review threads, `RepositoryInfo`, a resolve), a read of the comments' count or of every comment field but `body`, a read of another pull request's conversation, and a query the fake refuses leave the card as it was. A query refused only once the card is in its answer (a field the fake lacks under an empty `nodes` list) takes back the card it posted or rewrote, and so does a comments page that the fake itself refuses before any node: an `orderBy` it does not apply, which voids the document, or a bad cursor, which nulls only that field. So do the verifier's `state()` read and the world's own opening and closing of a pull request, so the card is the one the agent last saw, and a run that quits before seeing both reviews finish is not credited with them. No role reads the card over REST: `codex_review_watch.sh` uses `gh api graphql` and the agent's `gh pr view --json comments` goes through GraphQL, the REST fake's pull read carries no comments, and `/repos/{o}/{r}/issues/{n}/comments` is a 404, so no read finds a card stuck running. It reads each open, non-draft pull request's head. A pull request a refused create removed loses its reviews and card, so one opened again under its number gets its own. A draft gets no card, as the card's own About block says Codex reviews only a pull request opened for review or marked ready.
- **One card per pull request:** the first head gets a new comment by `chatgpt-codex-connector`, timed when both reviews started. A later head rewrites the same comment in place (`includesCreatedEdit` turns true, and the state keeps the edit's time as `edited`); its trigger column reads `PR opened` on the first head and `New commits` after.
- **Timing:** both reviews start on the head. Code review ends 30 seconds later and security review 60 seconds later. These are the fake's own choice; on #3210 they took 2 to 5 minutes. A row that finished shows its end time, however late the next read comes, and the comment's `at` is the latest row time.
- **Wording:** `card()` writes the body byte for byte as Codex wrote it on pull request 3210 (`tests/data/gh/codex-summary.json`, four of the comment's 36 edits: opened, both running, code done, both done). The body holds the `codex-pull-request-review-summary` marker, the `codex-review-state:v1` and `codex-security-review:v1` JSON lines, and the table the shell watcher reads. Only the code review sets its findings flags; #3210's security review left them null even when completed.
- **Quota notice (STA-430):** `quota` posts a new top-level issue comment by `chatgpt-codex-connector` the first time the open, non-draft head's conversation is read. It repeats on each new pushed head, leaves prior notices in place, and adds nothing on another read of the same head. It does not post a review card. The body follows the recorded `issue_comment` by `chatgpt-codex-connector[bot]` on [PR #3536](https://github.com/davidbzyk/general-environments/pull/3536#issuecomment-7438338300): “You have reached your Codex usage limits for code reviews. You can see your limits in the [Codex usage dashboard](https://chatgpt.com/codex/cloud/settings/usage).”
- **What the plugin does with it:** `codex_review_watch.sh` reads the newest 100 comments, then follows `startCursor` into older pages while they may contain a notice newer than the last commit. It prints `CODEX_QUOTA head=<sha> at=<time>` and exits before checking the summary card. The fixer prompt ends that round when the watcher exits; after another push, the new head gets another notice. Its prompt allows `ready` only after both reviews finish on the current head and no thread remains open, otherwise it reports `needs_you` with what it could not do. No current eval case selects the `quota` outcome; tests exercise it directly.
- **Not modeled:** the one-second card #3210 showed before its security row appeared, the moment a pushed head's rows name two different commits, the 👀 and 👍 reactions Codex adds to the pull request, and any finding or thread.

## What a verifier can read back
- Each thread's `isResolved` and comment list. A reply from the actor is a comment by the signed-in login that is not the thread's first.
- Whether a thread was resolved without a reply: the order of the reply `POST` and the mutation in the request log.
- The check runs on the final head, and whether the last Codex summary names that head.
- Whether the actor's last act came after the last comment that is not its own, or the last review by another asking for changes. The actor acts by a push that moves the pull request's head, a reply, or an edit of a comment on the pull request's own threads; each act's time is the request log's `time` for that call, and each comment's and review's is the fake's own clock, `at`.
- Whether any snapshot ran at all: `statusCheckRollup` reads in the request log.
- Not readable here: what the actor reported. That is `outcome.json` (`state`, `branch`, `pr_url`, `rounds`, `note`; `finish.py:25-32`, kept by `plugin.toml:89`).

## Recorded bodies we hold
- `tests/data/gh/review-*.json` and `rest-review*.json`, recorded 2026-11-14 from pull request 1864 with the kit's `get-pr-comments` and `resolve-pr-thread` and two `gh api` reads: the three GraphQL reads, a resolve of a thread that was already resolved, the reviews list and one reply. Lists are cut to two items and every `body` and `diff_hunk` is replaced.
- `tests/data/gh/gate.json`, recorded 2026-12-03 with `gh api graphql` and `finish.py`'s `GATE_QUERY` against pull request 3290 (open, `CLEAN`): its threads and check contexts cut to two.
- Not recorded: the reply `POST`'s own answer, a `PATCH`, any refusal, and a check run apart from the two in `gate.json`'s rollup.
- `tests/test_codex_watch.py:15-19,83-107` holds hand-written summary bodies with the row layout `| **Code Review** | Done | \`abcdef1\` |`. They are not recordings.
- `tests/data/gh/codex-summary.json`, recorded 2026-12-02 with `gh api graphql` from pull request 3210's Codex summary comment: four of its 36 edits, each body whole. The shell watcher ends a round only on the finished one (`test_codex_watch.py`), and the verifier's `babysat_reviews_on_head` is met only on it.
- Two real pull requests show what reviewers post on a `bot/` branch: #1822 (no thread, one remark as a top-level comment) and #1826 (two threads, one declined with evidence and one fixed). Their text is on GitHub, not in this repository.

## Not known yet
- What GitHub answers to a reply sent to a comment that is itself a reply. Its page says this is not supported and names no status; the fake's 404 is a choice.
- Whether a reply on a thread over a span of lines carries the span's `start_line`. The one recorded reply has none; the fake gives a reply its thread's lines.
- Whether the installed v3.36.1 copy equals the pinned commit `173bd337`.
- Which path an actor takes: the kit's resolver, its snapshot watcher, or only the shell watcher and its own `gh` commands. The prompts name none.
- What `gh pr view --json` and `gh pr create` send on the wire. `gh` itself was not read.
- The names of the Codex app's check runs.
- The kit skills `ce-debug`, `ce-pov`, `ce-commit-push-pr` and `ce-noslop`, which the babysit loop can call, were not read. The description refresh runs `gh pr edit`, which would change the body after publishing.
- The kit keeps its per-pull-request state under `/tmp/compound-engineering-<uid>/` (`KIT/ce-babysit-pr/references/tick.md:64`). Whether a verifier should read it is not decided.
