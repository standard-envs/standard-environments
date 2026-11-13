# Alert triage eval

An eval that runs this plugin, unchanged, inside a world of faked apps, and scores what the world
holds when the run is over.

- `goal.md` is the end state a run is scored against. It was written first.
- `world/` has one contract per outside app: every call the plugin makes to it, what a fake
  answers, the state it keeps, and what a verifier reads back. The contracts are read from the
  plugin's code; `tests/test_eval_world.py` fails when the code names a host no contract covers.

Not here yet, in the order they are built: the scenarios (a real alert email and the repository
at the commit before its fix), the fakes, the verifier, and the generator and `se.toml` that let
the app import the eval and refine the plugin's skill against it.

The plan is `.notes/plans/2026-11-13-alert-triage-eval-first-case.md`.
