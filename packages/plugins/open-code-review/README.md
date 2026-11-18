# open-code-review plugin

The Settings, Plugins card for Alibaba's Open Code Review, which
`.github/workflows/open-code-review.yml` runs on every pull request beside the code review team.
This folder holds no review code: the reviewer is the `davidbzyk/open-code-review` fork, pinned
by commit in the workflow.

`plugin.toml` is an external plugin (`external = true`): the app keeps the card's CLI, model and
credential and returns them to a runner that asks (`POST /settings/plugins/open-code-review/order`).
It never launches a run. The workflow asks at the start of every review: its `Read the card` step
runs `read-card.sh`, which calls the code-review tool's order client, installs the CLI the pick's
runner row names, and builds the session command from `agent-cli.toml`, one command per CLI the
card offers (`agent_cli.py` fills in the card's effort). After the review, `report-unreviewed.sh`
names each file the review left unreviewed and warns on the run.

`action.yml` runs the same steps for another repository on the review runners:

```yaml
runs-on: [self-hosted, review, "review-${{ github.run_id }}-${{ github.run_attempt }}"]
steps:
  - uses: davidbzyk/general-environments/packages/plugins/open-code-review@<commit>
    with:
      se-api-key: ${{ secrets.SE_API_KEY }}
      github-token: ${{ github.token }}
```

`okf/architectures/code-review-plugin.md` has the rest.
