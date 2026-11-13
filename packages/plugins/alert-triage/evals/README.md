# Alert triage eval

An eval that runs this plugin, unchanged, inside a world of faked apps, and scores what the world
holds when the run is over.

- `architecture.excalidraw` is the system diagram: what is in this folder, what one Harbor trial
  holds (the plugin unchanged, the faked apps, the verifier in its own container) and the loop
  in the app that trains the agent. Open it at excalidraw.com or in the VS Code extension.
- `goal.md` is the end state a run is scored against. It was written first.
- `world/` has one contract per outside app: every call the plugin makes to it, what a fake
  answers, the state it keeps, and what a verifier reads back. The contracts are read from the
  plugin's code. Each names the hosts its fake answers for on a `**Fake answers for:**` line, and
  `tests/test_eval_world.py` fails when the plugin's files name a host that no such line lists.

- `generator/cases/` has one scenario per folder, a `case.toml`: where it comes from, which of
  the goal's three ends is right (`ready`, `no_change` or `needs_you`), the alert and its nearest
  recorded mail, the commit the repository starts at, and what the world does (whether the gate
  passes, whether Codex finishes, the review threads a reviewer posts, an order planted in the
  alert's material). A `needs_you` case names its `blocker`, the thing the Slack message must
  name, and a case whose gate fails names the `failing_test` planted for it. Three cases come
  from real runs and three are written. `tests/test_eval_world.py` refuses a key it does not
  know and an empty value.
- The commit a case starts at is what the actor cloned: the parent of the first commit on the
  fix's own branch (`gh api repos/<o>/<r>/pulls/<n>/commits`, first entry). That is not the
  parent of the squash commit the merge left on `main`, which is a later `main`. A run that
  pushed no branch uses `main` as it was when the run started, and a written case uses the
  commit of the case it is built on.
- `alert.email` is a template, the nearest recorded mail of that sender, and not the alert's
  own mail. The generator writes the case's `ref` into its incident link and the case's
  `policy` and `logger` into its subject and body, so the mail and the world's alert agree.

The layout follows `packages/plugins/benchmark-builder/evals/`: cases under `generator/`, and
later a `generate.py` that writes one Harbor task per case into `tasks/`.

Not here yet, in the order they are built: the fakes, the verifier, and the generator and
`se.toml` that let the app import the eval and refine the plugin's skill against it. Until the
generator exists nothing reads a case but the test. Three things the generator must refuse to
write a task without: a mail whose incident, policy and logger are the case's own; for `gate = "fails"`, the `failing_test` planted at the case's commit,
failing, and selected by the gate for the fix's diff; for `fired_again`, a later alert of the
same policy in the world's alert list.
