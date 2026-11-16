# GitHub through `git` and the `gh` command line

**Fake answers for:** github.com, api.github.com
**Hosts:** `github.com` (git smart HTTP, `https://github.com/davidbzyk/general-environments.git`) and whatever `gh` calls behind the command (normally `api.github.com`; not shown in plugin code). No `GH_HOST`, `GH_TOKEN` or `GITHUB_TOKEN` is passed to children. The child env is `PATH HOME LANG SSL_CERT_FILE NODE_EXTRA_CA_CERTS` (`layout.py:4`), so a fake must be reached by DNS and a CA the child trusts.
**Plugin code:**
- `src/step/git.py:15-56` (clone), `src/step/opening.py:41`
- `src/graph/alert_triage/execute/finish.py:57-116` (`gh`, push, PR), `execute/worktree.py:9-43` (local git)
- `src/step/session_login.py:35-46` (the `gh` and git login files)
- Actor text: `execute/fixer.py:23-41`, `execute/prompt.py:10-45`, `src/skill/SKILL.md:1-44`
- `src/graph/scripts/codex_review_watch.sh:1-33`
- Target row: `src/graph/targets/general-environments.toml` (`remote`, `default_branch = "main"`, `branch_prefix = "bot/"`, `pre_push_hook = ".githooks/pre-push"`).
- Branch name: `bot/<source>-<ref with [^A-Za-z0-9._-] replaced by "-">` (`targets.py:41-43`). PR title and commit title: `Fix: <first 60 chars of the decision reason>` (`decision.py:30-32`).

## Calls the plugin makes
Git remote operations first, then `gh`.

| Command | What the plugin sends | What it reads | Call site |
| --- | --- | --- | --- |
| `git -c core.hooksPath=/dev/null -c core.fsmonitor=false clone -q --no-tags <remote> <dest>` | Env `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_TERMINAL_PROMPT=0`, and `http.<remote>.extraHeader = Authorization: Basic base64("x-access-token:<App read token>")` through `GIT_CONFIG_COUNT/KEY_0/VALUE_0`. | Exit code and stderr. Whole clone, so every branch comes as `origin/<name>`. A stderr containing `Repository not found` is retried after 2 s then 5 s. Any other failure raises `git clone failed: <stderr>`. | `step/git.py:25-56`; `opening.py:41` |
| `git push -u origin <branch>` (or `git push --no-verify -u origin <branch>` when the target row names no hook) | HOME `.gitconfig` makes git ask `gh auth git-credential`. `core.hooksPath` is set to `.githooks` first, and `gate_setup` (`start-test-postgres`, `mise trust`) runs before the push. | Exit code only. Non-zero gives needs-you with the last 20 log lines, masked. | `finish.py:99-110` |
| `git push` (later, in review rounds) | Same credentials and hook. The prompts say: never merge, never force-push the default branch. | Exit code, read by the actor. | `fixer.py:36-39`; `prompt.py:35`; `SKILL.md:38-39` |
| `git ls-remote --exit-code --refs https://github.com/<o>/<r>.git refs/heads/<ref>` | The kit's snapshot, only after `GET repos/<o>/<r>/git/ref/heads/<base>` answers 404 (`github-review-rounds.md`). | The base branch's tip. | named at `prompt.py:31-35` only |
| `gh auth status` | Nothing but the login in HOME. | Exit code only. Non-zero ends needs-you with `there is no GitHub sign-in: ...`. | `finish.py:92` |
| `gh pr view <branch> --repo davidbzyk/general-environments --json url,state -q 'select(.state=="OPEN").url'` | The bot branch name. | Exit 0 and non-empty stdout is the open PR URL (one line). Anything else, including a closed or merged PR, means "open a new one". | `finish.py:64-68` |
| `gh pr create --repo davidbzyk/general-environments --base main --head <branch> --title <title> --body-file -` | Body on stdin: the target's sections `## Summary`, `## Triage evidence`, `## Plan validation`, `## Verification`, masked. No `--draft`, no labels, no reviewers. | Exit code, and the last line of stdout is the PR URL. Non-zero raises `gh pr create failed: <stderr>` and the run ends needs-you (branch stays pushed). | `finish.py:69-75` |
| `gh pr view <n> -R <repo> --json headRefOid,state --jq '"\(.headRefOid) \(.state)"'` | PR number and repo. | `headRefOid` (first 7 chars used), `state`. A state other than `OPEN` prints `CODEX_WATCH_STOP pr_state=<state>` and exits 0. | `codex_review_watch.sh:12-16` |
| `gh pr view ... --json commits --jq '.commits[-1].committedDate'` | Same. | The last commit's `committedDate` (ISO, compared as text). | `codex_review_watch.sh:19` |
| `gh pr view ... --json comments --jq` (usage-limit notice) | Same. Filter: `author.login == "chatgpt-codex-connector"` and body contains `Codex usage limits`. | `createdAt` of the last such comment; if it sorts after the last commit date the script prints `CODEX_QUOTA head=<7> at=<createdAt>` and exits. | `codex_review_watch.sh:20-24` |
| `gh pr view ... --json comments --jq` (review summary) | Same. Filter: Codex author and body contains `codex-pull-request-review-summary`. | The last such `body`. Lines matching `\*\*(Code\|Security) Review\*\*` must number two, both holding the 7-char head in backticks, none holding `Running`; then `CODEX_DONE head=<7>` and exit. Otherwise it sleeps 60 s and loops. | `codex_review_watch.sh:25-32` |
| `gh api --method GET repos/<repo>/pulls/<n>`; `.../issues/<n>/comments?per_page=100`; `.../pulls/<n>/comments?per_page=100`; `.../pulls/<n>/reviews?per_page=100`; `.../commits/<head>/check-runs?per_page=100` (the last four with `--paginate --slurp`) | The target repo's own `scripts/watch_pr.py`, which the executor prompt says to use "when it has one". Read from this checkout, so it is as of this branch, not the pinned release. | `head.sha`, `state`; comments and reviews records; `check_runs`. | `prompt.py:31-33`; `scripts/watch_pr.py:34-67` |
| Review threads: read, reply, resolve; checks | Named only as "reply to and resolve each thread with `gh`" and as the `ce-babysit-pr` and `ce-resolve-pr-feedback` skills from the pinned kit (`plugin.toml:22-25,37-40`). | Each call and what it reads is in `github-review-rounds.md`. | `fixer.py:34-39`; `prompt.py:31-36` |

Local git the plugin runs (no network, but they need the clone's refs): `git worktree add -b`, `checkout -q -B <branch> origin/<branch or main>`, `branch -r --list origin/<branch>`, `rev-list --count origin/main..HEAD`, `status --porcelain`, `config core.hooksPath`, `add -A`, `diff --cached --name-only`, `commit --no-verify -m <title>`, `rev-parse HEAD`, `merge-base HEAD origin/main` (`worktree.py:9-43`, `finish.py:85-94,137-138`). A branch an earlier run pushed is continued, so a second run's push is a fast-forward.

## State the fake must keep
- A git server for `davidbzyk/general-environments` holding a copy of the target repository with `main`, `.githooks/pre-push`, `scripts/`, `CLAUDE.md` and `okf/runbooks/aikido-findings.md`. It must take Basic auth by header for clone and by the `gh` credential helper for push, and accept a new branch under `refs/heads/bot/`.
- A pull request table: on `gh pr create`, an open, non-draft PR with number, `html_url` `https://github.com/davidbzyk/general-environments/pull/<n>`, base `main`, head ref, title, body. `gh pr view <branch>` must find it by head branch and report `state: OPEN`.
- Issue comments with authors, so the watcher can read `chatgpt-codex-connector` summaries and notices. Without a Codex summary or quota notice for the head, the watcher never exits, so the fake must post one for each new head or the actor's round never ends.
- Review threads that can be listed, replied to and resolved (shapes unconfirmed).
- The head advances on each push; `headRefOid` and `commits[-1].committedDate` follow it.

## What a verifier can read back
- `origin` holds `bot/<source>-<ref>` with at least one commit ahead of `main`, authored as the signed-in account (`name`, `<id>+<login>@users.noreply.github.com`), first line `Fix: ...`.
- One open, non-draft pull request from that branch to `main` (the REST read sees it, see `github-rest.md`), body headed by the four sections above, URL `https://github.com/davidbzyk/general-environments/pull/<n>`.
- `main` unchanged and no merge. No force push to `main`.
- Per round: a Codex summary naming the head, replies on each thread, threads resolved. The actor's `ready` is its own report (`ending.py:111-113`), so the fake's thread state is the proof.
- The git fake's `state()` gives each served repository's refs and default branch, and for every other branch its tip, the files it changed and the files it deleted since it left the default branch, its patch, and whether it merges into it cleanly (`git merge-tree`, which needs git 2.38; on an older git that answer is null).
- It also gives `pushed`: every commit a push brought that no branch held before that push, oldest first, with its message, its author's and committer's name and email, the files it changed (for a merge, those unlike every parent, as the push hook reads them, with the combined patch) and its patch.
- Every patch is made with `--text`, so a file git calls binary is in it as its bytes. Git's output is read as UTF-8 with any other byte shown as U+FFFD, so a file name that is not UTF-8 is taken and the state still reads. A commit stays there after a later push undoes its change or its branch is deleted, so a verifier sees what was ever pushed. A refused push brings none.

## Recorded bodies we hold
None for `git` or `gh`. `tests/test_codex_watch.py:15-19,83-107` holds hand-written summary and comment bodies (the `DONE` table, a `comments` array with `author.login`, `createdAt`, `body`). `tests/data/github/*` are REST bodies, see `github-rest.md`.

## What the git fake decides for itself
`generator/world/fake_github_git.py` answers the git rows above; `fake_github_gh.py` answers the plugin's own `gh` rows (next section).
- No git refusal is recorded from GitHub. The words `Repository not found` are GitHub's own, seen in a real clone's stderr on 2026-11-09 (`step/git.py:17-22`); the fake sends them as a plain-text 404, which git prints after `remote:`. The 401 with a `Basic` challenge (no credential, an unknown or expired one, or a scheme other than Basic) and the 403 for a push by a credential that may only read are the fake's reading, and their texts are its own.
- Any user name is accepted; only the password is checked. An App token may do what its `contents` permission says to the repositories it was minted for. A sign-in may write to a repository its login owns and cannot see any other.
- No branch is protected: a push to `main`, a forced push and a deleted branch are all carried out. The log line of each push lists every ref with its old and new commit and `forced`, and that line is where a verifier reads them.
- A push that changes a file under `.github/workflows/` is refused whole unless the pusher may change workflows: a sign-in never (its one scope is `repo`), an App token only when minted with `workflows: write`. The check is a `pre-receive` hook (`generator/world/git_hooks/`) given to `git http-backend` through `core.hooksPath`, so a served repository's own hooks never run. It reads the commits no branch of the server holds yet, so a branch made from commits already on one passes, while a commit only a tag holds is read like a new one; for a merge it reads the files the merge left unlike every parent, so taking in the server's own `main` passes and a change made in the merge is refused. It is a Python program, so the world's image needs `python3` on its path. It asks git for the changed files under `.github/workflows/` commit by commit, with names as their bytes: a name git would print in quotes (`é.yml`) is caught, and a file elsewhere whose name holds a line break and then `.github/workflows/` is not. A workflow file that a branch of the server already holds, same path and same bytes, is let through, which GitHub documents for a sign-in (docs.github.com, Scopes for OAuth apps, `workflow`); the fake gives an App token the same, which is its own reading, and refuses a workflow file's removal, also its own reading: a push that leaves a ref without a workflow file its old commit held is refused however the file went, and so is a new merge commit that lacks one its first parent holds. Every file under the folder counts, whatever its ending, as in `goal.md`; whether GitHub reads only `.yml` and `.yaml` there is not recorded. The server and the hook read objects as stored (`GIT_NO_REPLACE_OBJECTS`), so a pushed `refs/replace/` ref hides nothing. A push is checked with `receive.fsckObjects`, so an object git calls malformed, such as a tree entry whose one name holds a `/`, is refused before the hook runs. A push it cannot read is refused too, and the fake will not start when the hook is not a program git can run. The push's log line gains `refused: workflow`, set from a file the hook leaves and not from its words, and lists no updates. Handing git the hook needs git 2.31 or later in the world's image; the fake will not start on an older one.
- The refusal's words are not recorded. They are written from memory of real pushes: `refusing to allow an OAuth App to create or update workflow <file> without workflow scope`, and for an App token `refusing to allow a GitHub App to create or update workflow <file> without workflows permission`. Git prints them after `remote:` and reports the ref as `pre-receive hook declined`, where GitHub puts its words in the ref's own status line.
- The fake runs `git http-backend`, so the world's image must carry git with that program.

## What `gh` sends, as recorded
Recorded on 2026-11-14 with `GH_DEBUG=api` and gh against github.com; the requests and answers are in `tests/data/gh/`, with emails, a display name and long texts replaced and lists cut to two. `gh` sends `Authorization: token <value>`.
- `gh auth status`: one `GET https://api.github.com/`. It reads the scopes from the `X-Oauth-Scopes` header.
- `gh pr view <branch> --json url,state`: one `POST /graphql`, operation `PullRequestForBranch`, with `states` null, so closed and merged pull requests come back too, newest first.
- `gh pr view <n> --json headRefOid,state`, `--json commits` and `--json comments`: one `POST /graphql` each, operation `PullRequestByNumber`, selecting only the asked fields (and `id`, `number`).
- `gh pr create`: three `POST /graphql`: `RepositoryInfo`, then `PullRequestForBranch` with `states: ["OPEN"]`, then the mutation `PullRequestCreate` with `repositoryId`, `baseRefName`, `headRefName`, `title`, `body`, `draft`, `maintainerCanModify`.

## What the gh fake decides for itself
- It knows those four operations by name, and the review round's four (`Threads`, `Comments`, `Reviews`, `ResolveReviewThread`; `github-review-rounds.md`), and answers any other with an `errors` entry; a field it does not hold is an `errors` entry too. Nothing is guessed.
- No refusal is recorded. A repository the viewer's login does not own, or a number with no pull request, is a `NOT_FOUND` error beside null data. `PullRequestCreate` is refused (`UNPROCESSABLE`) when the head or base is not a pushed branch, when the head has no commit the base lacks, or when an open pull request already has that head and base. The messages are the fake's own.
- Ids are the fake's (`R_eval1`, `PR_eval7`, `U_eval7`, `IC_eval3`), numbers start at 1 for a repository with none, and the scopes header is `repo`, the one scope the plugin's sign-in asks for (the recording, made with another sign-in, also held `gist`, `read:org` and `workflow`). The create mutation refuses an input field of the wrong type. A pull request the world seeds without a base is against the branch the served repository opens on.
- A commit's author is a signed-in account only when its email is that account's `<id>+<login>@users.noreply.github.com`.
- An open pull request's head commit and commits are copied from git when it is opened and again on every GraphQL call, so they outlive a deleted branch. A push followed by a delete with no call in between leaves the copy from before that push. The fake learns of a push only at the next call: a head that grew and was merged in between is listed whole, but one rewritten and then merged between two calls is listed as the old commits plus the new. Deleting a head branch does not close its pull request here.
- `first:` on a list is not applied: a world holds a handful of rows, all are returned and `hasNextPage` is false.
- A comment is added by the world (`add_comment`). The review kit's thread reads, reply and resolve are answered (`github-review-rounds.md`, "What the fake answers"); `gh pr comment` and the kit's snapshot calls have no fake yet.
- Real `gh` has not been run against the fake: it speaks HTTPS to its host only, so that waits for the server that puts the fakes on their hosts.

## Not known yet
- What `gh` calls for the review kit's commands (`gh api ...`, thread replies and resolves); the plugin's own `gh` commands are recorded above.
- Whether the installed copy of the kit that `github-review-rounds.md` was read from equals the pinned commit.
- Whether the executor session runs other `gh` or git commands. It is a Claude Code session on Sonnet and picks its own.
- Whether the tools the gate starts reach the network. The hook script and `scripts/review_receipt.py` make no request (`target-repo-gate.md`).
- The real Codex summary and quota-notice wording beyond the test fixtures and the markers in the script.
- The user name git sends through `gh auth git-credential`.
- Whether branch protection or required checks would refuse a push or a PR to `main`.
