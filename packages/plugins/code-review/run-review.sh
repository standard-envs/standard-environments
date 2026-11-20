#!/usr/bin/env bash
# Review one pull request with the review team and post the result. Called by action.yml;
# runs the same way on a laptop given the CR_* variables (CR_DRY_RUN=DIR posts nothing).
set -euo pipefail
repo=${GITHUB_WORKSPACE:-$PWD}
work=${RUNNER_TEMP:-$HOME/.cache/code-review-ci}/code-review
rm -rf "$work" && mkdir -p "$work"
# The agents may write anywhere in the checkout, .code-review/ included, so everything below runs
# from a copy taken before they start, outside the checkout.
here="$work/tool"
cp -R "$(cd "$(dirname "$0")" && pwd)" "$here"
export PYTHONPATH="$here/src"
# Agents can write inside the checkout, so Python never imports from the working directory:
# -P drops it from the path, and every Python step runs from this folder instead.
py=(python3 -P)

# The files this pull request changes, less the review tool itself.
# The change is measured from the merge base, as GitHub shows it: the target's tip may have moved.
base=$(git -C "$repo" merge-base "$CR_BASE" "$CR_HEAD")

# NUL-separated, so a name git would quote (non-ASCII, spaces) arrives as itself; deleted files
# count; --path=VALUE keeps a name that looks like an option a value.
changed=()
while IFS= read -r -d '' path; do
  case "$path" in .code-review/*|.code-review-out/*|"") ;; *) changed+=("$path") ;; esac
done < <(git -C "$repo" diff --no-ext-diff -z --name-only --diff-filter=ACMRD "$base" "$CR_HEAD")
# Files .gitattributes marks linguist-generated or linguist-vendored (snapshots, generated output)
# are skipped, as GitHub collapses them. The marks are read from the base, so a change cannot
# mark itself unreviewed. check-attr answers two attributes per path, in order.
# A git that cannot read them (check-attr --source needs 2.40) fails the run: skipping on an
# error would pass a change nobody reviewed.
paths=()
if [ ${#changed[@]} -gt 0 ]; then
  marks="$work/marks"
  if ! printf '%s\0' "${changed[@]}" | git -C "$repo" check-attr -z --stdin --source "$base" \
       linguist-generated linguist-vendored > "$marks"; then
    echo "code-review: git check-attr could not read the skip marks (git 2.40 or newer is needed)" >&2
    exit 2
  fi
  while IFS= read -r -d '' path && IFS= read -r -d '' _ && IFS= read -r -d '' generated \
        && IFS= read -r -d '' _ && IFS= read -r -d '' _ && IFS= read -r -d '' vendored; do
    case "$generated $vendored" in set\ *|true\ *|*\ set|*\ true) ;; *) paths+=("--path=$path") ;; esac
  done < "$marks"
fi
if [ ${#paths[@]} -eq 0 ]; then
  echo "code-review: no changed files outside .code-review/ and the generated or vendored ones, nothing to review"
  exit 0
fi

# CR_REGISTRY swaps in another runners.toml, and CR_RUNNER another row (a test's fake agent).
registry=()
if [ -n "${CR_REGISTRY:-}" ]; then registry=(--registry "$CR_REGISTRY"); fi

# The plugin's card in Settings, Plugins says which CLI, model and credential review this pull
# request. The SE key is the admin's who saved the card. CR_ORDER names a prepared order (tests).
order=${CR_ORDER:-$work/order}
# No login copy outlives this script: not the order it fetches (on a laptop, under ~/.cache), nor
# an agent's home, so `keep-run` uploads the run folder without one.
trap 'rm -rf "$work/order"; find "$work/runs" -type d -name home -prune -exec rm -rf {} + 2>/dev/null || true' EXIT
if [ -z "${CR_ORDER:-}" ]; then
  : "${SE_API_KEY:?set the SE_API_KEY secret to the SE key of the admin who saved the card}"
  mkdir -p "$order/home"
  (cd "$here" && "${py[@]}" -m review_core.ci.order --api-url "${CR_API_URL:?set the api-url input}" \
    --plugin "${CR_PLUGIN:-code-review}" --home "$order/home" --env-file "$order/run.env" \
    --out "$order/order.json" --repo "$CR_REPO" --pr "$CR_PR" ${registry[@]+"${registry[@]}"})
fi
fact() {
  "${py[@]}" -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' \
    "$order/order.json" "$1"
}
if [ "$(fact status)" = off ]; then exit 0; fi  # the card is switched off: no review, a green job
runner=${CR_RUNNER:-$(fact runner)}
credential=$(fact credential)
effort=$(fact effort)
# The row says how its CLI is installed, so no workflow names one.
install=$(fact install)
# It runs outside the checkout and without the job's two tokens, as it did as a step of its own.
if [ -n "$install" ] && [ -z "${CR_SKIP_INSTALL:-}" ]; then
  (cd "$work" && env -u GITHUB_TOKEN -u SE_API_KEY bash -ec "$install")
fi

# The agents may write only inside the checkout, so the findings go there.
out="$repo/.code-review-out"
rm -rf "$out"


# The earlier threads, read with the token, for the reviewers (outside the checkout, so a PR cannot
# plant one). CR_PRIOR_REVIEW names a prepared file instead (tests); a dry run calls no GitHub API.
prior_file="$work/prior-review.md"
rm -f "$prior_file"
if [ -n "${CR_PRIOR_REVIEW:-}" ]; then
  cp "$CR_PRIOR_REVIEW" "$prior_file"
elif [ -z "${CR_DRY_RUN:-}" ]; then
  history=("${py[@]}" -m review_core.ci.history --repo "$CR_REPO" --pr "$CR_PR" --out "$prior_file"
           --repo-dir "$repo" --head "$CR_HEAD")
  if [ -n "${CR_BOT:-}" ]; then history+=(--bot "$CR_BOT"); fi
  (cd "$here" && "${history[@]}") || true
fi
prior=()
if [ -s "$prior_file" ]; then prior=(--prior-review "$prior_file"); fi

# The run's credentials: blanked in any agent error the review prints, refused in what it posts.
guard=(--secret-env SE_API_KEY)
# Review (PR 1816): a sign-in's variables are its token alone (`plugin_runs.external_order`), so
# every value in this file is a credential; an API-key pick's address and model are not guarded.
if [ "$credential" = sign_in ]; then
  guard+=(--secret-env-file "$order/run.env")
  while IFS= read -r -d '' file; do guard+=(--secret-file "$file"); done \
    < <(find "$order/home" -type f -print0)
fi

# The review never sees the GitHub token; only the post below gets it.
status=0
(cd "$here" && env -u GITHUB_TOKEN "${py[@]}" -m review_core.cli review --repo "$repo" --base "$base" \
  --head "$CR_HEAD" --runner "$runner" --model "$(fact model)" --effort "${effort:-high}" \
  --order-env "$order/run.env" --home-files "$order/home" --out "$out" --runs "$work/runs" \
  ${registry[@]+"${registry[@]}"} "${guard[@]}" \
  ${prior[@]+"${prior[@]}"} "${paths[@]}") || status=$?

# A failed run still has a review.json; post it so the pull request shows the failure.
# The agents could read the login; the poster refuses to post any of its values.
post=("${py[@]}" -m review_core.ci.github --runs "$work/runs" --repo-dir "$repo" --base "$base"
      --head "$CR_HEAD" --repo "$CR_REPO" --pr "$CR_PR" --summary "$out/pr-summary.md" "${guard[@]}")
# A CLI may rewrite its login while it runs; the poster checks against each agent's copy too.
if [ "$credential" = sign_in ]; then
  while IFS= read -r -d '' file; do
    while IFS= read -r -d '' copy; do post+=(--secret-file "$copy"); done \
      < <(find "$work/runs" -type f -path "*/home/${file#"$order/home/"}" -print0)
  done < <(find "$order/home" -type f -print0)
fi
if [ -n "${CR_DRY_RUN:-}" ]; then post+=(--dry-run "$CR_DRY_RUN"); fi
if [ -n "${CR_TITLE:-}" ]; then post+=(--title "$CR_TITLE"); fi
if [ -n "${CR_BOT:-}" ]; then post+=(--bot "$CR_BOT"); fi
(cd "$here" && "${post[@]}")
exit "$status"
