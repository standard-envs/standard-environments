# Grok Build native fixture

`chat_history.jsonl` is one session grok 1.0.70 wrote during a Grok 4.7 code-review
trial (job 0577063f, step `compliance`, session 0eb04cd2), copied read-only from the
trial's agent layer in the content store. The first ten and last four messages are
kept in grok's own shape; strings over 400 characters are cut, the reasoning items'
`encrypted_content` is masked, and every string passed through `ge_cli_core.scrubber`.
The plugin trace tests convert it with Harbor's grok-build agent.
