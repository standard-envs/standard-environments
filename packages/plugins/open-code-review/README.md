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
names each file the review left unreviewed and warns on the run, and `keep-traces.sh` copies each
session's trace (its turns, tool calls and token counts) from the files each `agent-cli.toml` row
names in `traces` and from the fork's own `.opencodereview/sessions`, with this job's credentials
blanked, for the `open-code-review-traces-<run id>-<attempt>` artifact.

`action.yml` runs the same steps for another repository on the review runners. GitHub lets
another repository download this private action only while general-environments' Actions access
is set to the owner's repositories (`access_level=user`, TM-37 in
`okf/architectures/security-threat-model.md`); the SE key and the job token do not grant that.
The job token posts the review, so the job needs `pull-requests: write`:

```yaml
runs-on: [self-hosted, review, "review-${{ github.run_id }}-${{ github.run_attempt }}"]
permissions:
  contents: read
  pull-requests: write
steps:
  - uses: davidbzyk/general-environments/packages/plugins/open-code-review@<commit>
    with:
      se-api-key: ${{ secrets.SE_API_KEY }}
      github-token: ${{ github.token }}
```

Call it once per job. The pinned fork writes its result to fixed `/tmp` paths and uploads one
`ocr-review-result-<run id>-<attempt>` artifact, and the traces go up as one
`open-code-review-traces-<run id>-<attempt>` artifact, so a second call in the same job would find
the first call's files and clash on those names.

`okf/architectures/code-review-plugin.md` has the rest.
