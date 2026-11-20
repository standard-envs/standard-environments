#!/usr/bin/env bash
# Usage: copy-review-plugins.sh REPO_DIR... Puts the two review plugins at this HEAD (no evals/, generator/,
# tests/) and their workflows into each clone's plugins/ and .github/workflows/; commits nothing.
set -euo pipefail

if [ "$#" -eq 0 ]; then
  echo "usage: scripts/copy-review-plugins.sh REPO_DIR..." >&2
  exit 2
fi

src=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
# One commit for the whole copy, as HEAD read again later could have moved.
head=$(git -C "$src" rev-parse --verify 'HEAD^{commit}')
commit=$(git -C "$src" rev-parse --short=9 "$head")
shared=$(git -C "$src" rev-parse --path-format=absolute --git-common-dir)
plugins=(code-review open-code-review)
workflows=(code-review.yml open-code-review.yml)
# Every path a copy writes. A clone with uncommitted changes in any of them is refused untouched.
owned=(plugins/README.md plugins/.gitignore "${plugins[@]/#/plugins/}" "${workflows[@]/#/.github/workflows/}")
# Bytecode Python writes when a copy runs is rebuilt from the code and holds no one's work, so it
# neither stops a copy nor outlives one; any other file under __pycache__ still stops it.
guarded=("${owned[@]}" ':(exclude,glob)**/__pycache__/*.pyc')

for dir in "$@"; do
  top=$(git -C "$dir" rev-parse --show-toplevel 2>/dev/null) || {
    echo "copy-review-plugins: $dir is not a git clone" >&2
    exit 1
  }
  # Any worktree of this repository shares its git folder; it holds the plugins in packages/plugins.
  if [ "$(git -C "$top" rev-parse --path-format=absolute --git-common-dir)" = "$shared" ]; then
    echo "copy-review-plugins: $dir is a checkout of this repository, whose plugins are in packages/plugins" >&2
    exit 1
  fi
  # Ignored files and ones a clone's status.showUntrackedFiles hides would go with `rm -rf` too.
  # A status git cannot read is no proof the clone is clean, so nothing is copied.
  changes=$(git -C "$top" status --porcelain --ignored --untracked-files=all -- "${guarded[@]}") || {
    echo "copy-review-plugins: cannot read the status of $dir, so nothing is copied" >&2
    exit 1
  }
  if [ -n "$changes" ]; then
    echo "copy-review-plugins: $dir has uncommitted changes in the files a copy replaces:" >&2
    git -C "$top" status --short --ignored --untracked-files=all -- "${guarded[@]}" >&2
    exit 1
  fi
  # A link among the paths written could point out of the clone, and cp would write through it.
  for rel in plugins .github .github/workflows "${owned[@]}"; do
    if [ -L "$top/$rel" ]; then
      echo "copy-review-plugins: $dir/$rel is a link; a copy writes only real folders and files" >&2
      exit 1
    fi
  done
done
dirty=$(git -C "$src" status --porcelain --untracked-files=no -- packages/plugins .github/workflows)
if [ -n "$dirty" ]; then
  echo "copy-review-plugins: uncommitted changes here are not copied; the copy is of HEAD $commit" >&2
fi

stage=$(mktemp -d "$shared/copy-review-plugins.XXXXXX")
trap 'rm -rf "$stage"' EXIT
git -C "$src" archive "$head" "${plugins[@]/#/packages/plugins/}" | tar -x -C "$stage"
for plugin in "${plugins[@]}"; do
  rm -rf "$stage/packages/plugins/$plugin"/{evals,generator,tests}
done

# The code-review workflow: its header names the generator a copy leaves out, and its
# workflow_call trigger (with the comment above it) is called by a workflow only this repo has.
header="# The review tool is plugins/code-review/, copied from general-environments' packages/plugins."
git -C "$src" show "$head":.github/workflows/code-review.yml | sed 's#packages/plugins#plugins#g' |
  awk -v header="$header" '
  !named && /^#/ { next }
  !named { print header; named = 1 }
  /^  #/ { held = held $0 "\n"; next }
  /^  workflow_call:/ { held = ""; next }
  { printf "%s", held; held = ""; print }
  END { printf "%s", held }
' >"$stage/code-review.yml"
git -C "$src" show "$head":.github/workflows/open-code-review.yml |
  sed 's#packages/plugins#plugins#g' >"$stage/open-code-review.yml"
for workflow in "${workflows[@]}"; do
  # Not grep -q: stopping at the first match, it leaves the first grep a SIGPIPE that fails the pipe.
  if grep -vxF "$header" "$stage/$workflow" | grep -e packages/plugins -e workflow_call >/dev/null; then
    echo "copy-review-plugins: $workflow still names packages/plugins or workflow_call; the rewrite missed a line" >&2
    exit 1
  fi
done

for dir in "$@"; do
  top=$(git -C "$dir" rev-parse --show-toplevel)
  mkdir -p "$top/plugins" "$top/.github/workflows"
  for plugin in "${plugins[@]}"; do
    rm -rf "${top:?}/plugins/$plugin"
    cp -R "$stage/packages/plugins/$plugin" "$top/plugins/$plugin"
  done
  # Review (this branch), shown invalid: in all three repositories plugins/ holds only the two copies
  # and this README (read 2026-11-19), and whatever is replaced was committed (checked above), so
  # `git diff` shows it and `git checkout` brings it back.
  printf '%s\n' "# plugins" "" "The code-review and Open Code Review plugins, copied from \`davidbzyk/general-environments\` \`packages/plugins/\` at $commit (without \`evals/\`, \`generator/\` and \`tests/\`). Change them there, then copy them here again with its \`scripts/copy-review-plugins.sh\`." >"$top/plugins/README.md"
  # Without it, a clone that does not ignore bytecode commits what a run of the copy writes.
  printf '%s\n' "# Python writes bytecode beside the plugins' code when it runs here; none of it is committed." "__pycache__/" >"$top/plugins/.gitignore"
  for workflow in "${workflows[@]}"; do
    cp "$stage/$workflow" "$top/.github/workflows/$workflow"
  done
  echo "copy-review-plugins: $top now holds the review plugins at $commit; review and commit it there"
done
