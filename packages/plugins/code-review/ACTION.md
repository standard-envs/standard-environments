# Custom Code Review

A team of seven reviewers (security, tests, correctness, architecture, code quality, compliance,
language) and a validator review every pull request on a GitHub runner. The findings are posted
as one review, with inline comments on the lines they concern, plus a summary comment that is
updated on every push.

This folder is the tool itself. In general-environments it is maintained here
(`okf/architectures/code-review-plugin.md`) and takes its settings from the platform. A copy that
`action/install.sh` from the code-review repository installed in another repository still signs
in from that repository's own secrets until it is moved over. Another of the owner's repositories
can instead call this folder by commit, after checking out the pull request's head:
`uses: davidbzyk/general-environments/packages/plugins/code-review@<commit>` with the same inputs
(Other repositories in `okf/architectures/code-review-plugin.md`). That checkout must set
`persist-credentials: false`, as this repository's workflows do: the reviewers work in it, and
leaving the job token out of their environment does not remove the copy `actions/checkout`
otherwise keeps in the checkout's git config.

## Choose the CLI, model and credential

An admin picks them on the **Code review** card in Settings, Plugins on the platform: Codex or
Claude Code on a sign-in or a saved API key, or Antigravity on a sign-in. The workflow asks the
platform for that pick at the start of every review, so a saved change applies to the next push
with no commit. Setting the card's access to Off stops reviews: the job ends green and posts
nothing.

## Give the workflow a key

1. As the admin who saved the card, create an SE key in Settings, API keys.
2. Store it as a repository secret (`gh` asks for the value):

       gh secret set SE_API_KEY -R OWNER/REPO

The key must belong to the admin whose credential the card saved; another admin's key is
refused. SE keys expire, 90 days unless you choose up to a year. When the key has expired, or
the card is not set up, the review check fails and its log gives the platform's reason.

## What each pick runs

| Pick | Runner row | How the reviewers run |
|---|---|---|
| Codex, sign-in | `codex-ci` | One Codex session starts them as sub-agents |
| Codex, API key | `codex-ci-key` | The same, calling the platform gateway with the SE key |
| Claude Code, sign-in or API key | `claude-ci` | Each reviewer is its own session |
| Antigravity, sign-in | `agy-ci` | Each reviewer is its own session |

Each row in `src/review_core/launcher/runners.toml` says how its CLI is installed, so the
workflow names none. A review whose reviewers each run as their own session posts its findings
without a summary of the change.

A reviewer's file counts only when its own session record shows the model that was asked for.
Codex and Claude Code also record their effort and version, which are held the same way.
Antigravity records neither, so the footer shows its effort as "asked for" and its version as
"not recorded".

## Options

Set these under `with:` in `.github/workflows/code-review.yml`.

| Input | Default | What it does |
|---|---|---|
| `se-api-key` | required | The SE key of the admin who saved the card |
| `api-url` | `https://dev.standardenvs.com/api/ge` | The platform API the card is read from |
| `plugin` | `code-review` | The plugin whose card is read |
| `title` | `Custom Code Review` | Heading of the review and the summary comment |
| `keep-run` | `false` | Upload the run folder as an artifact (see below) |
| `bot-login` | `github-actions[bot]` | The account reviews are posted as |

## Which pull requests are reviewed

Every non-draft pull request opened from a branch of this repository, on open, on each push and
when it is marked ready. In general-environments, `code-review-base-change.yml` also re-reviews a
pull request whose base branch changes; a title or body edit starts no review. Pull requests from forks and from Dependabot get no secrets on GitHub,
so they are skipped. The files under `.code-review/` are never reviewed.

Files that `.gitattributes` marks `linguist-generated` or `linguist-vendored` are skipped too, the
same files GitHub collapses in a pull request's diff. Mark snapshots, copied third-party code and
generated output there:

    research/** linguist-vendored
    dist/** linguist-generated

## Security

The reviewers read pull request text, which anyone opening a pull request can shape. The action
limits what a misled reviewer can do:

- It runs only for branches of this repository, so only people who can push here are reviewed.
- The tool runs from a copy outside the checkout, so reviewers cannot change the code that posts.
- The job token is not left in the checkout, and the review step never sees it.
- Before anything is posted, the text is checked against the pick's login, the SE key and the
  GitHub token; on a match nothing is posted and the check fails.
- A ChatGPT account's connected apps, computer use and browser use are switched off for Codex
  reviewers.
- The run folder, which holds every command the reviewers ran and its output, is uploaded only
  when `keep-run` is `true`. Anyone who can read the repository can download an artifact.

The reviewers can still read the credential on the runner: a sign-in pick's login, or on an
API-key pick the SE key itself. Codex's commands have no network. Claude Code's settings ask
it to keep its commands' writes inside the checkout (shown on macOS, not yet on the Linux runner)
and do not block network, and Antigravity runs with no sandbox of its own.
Treat the card's credential and the SE key as something a hostile pull request from a
collaborator could reach.
