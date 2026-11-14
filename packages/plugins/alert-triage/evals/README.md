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

Not here yet, in the order they are built: the scenarios (a real alert email and the repository
at the commit before its fix), the fakes, the verifier, and the generator and `se.toml` that let
the app import the eval and refine the plugin's skill against it.
