# open-code-review plugin

The Settings, Plugins card for Alibaba's Open Code Review, which
`.github/workflows/open-code-review.yml` runs on every pull request beside the code review team.
This folder holds no review code: the reviewer is the `davidbzyk/open-code-review` fork, pinned
by commit in the workflow.

`plugin.toml` is an external plugin (`external = true`): the app keeps the card's CLI, model and
credential and returns them to a runner that asks (`POST /settings/plugins/open-code-review/order`).
It never launches a run. The workflow does not ask yet: it still reads its repository variables and
the `CODEX_AUTH_JSON_B64` secret (`okf/architectures/code-review-plugin.md`).
