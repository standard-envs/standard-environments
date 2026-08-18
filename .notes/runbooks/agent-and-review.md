# Runbook — agent, judge, and independent review

This is the operating contract for implementation agents, Harbor trial agents,
judges, and the independent ticket review. The detailed failure modes live in
the local `archipelago-to-harbor` plugin:

```
/Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor
```

Every agent assigned Harbor, verifier, image, authentication, or dataset work
must read the applicable `skills/*/SKILL.md` completely before changing code.
The source directory is not a Git checkout, so its exact inputs are locked in
`archipelago-skills.sha256`; verify that file before dispatching a new wave.
Claude sessions load the package directly while it is local:

```
claude --plugin-dir /Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor
```

## Trial roles

- Default measured agent: Claude Code on `claude-sonnet-5`.
- Default independent judge: Codex on `gpt-5.2`.
- Keep the families crossed. A model family does not grade its own work unless
  a ticket explicitly measures judge agreement.
- Before a sweep, verify that the subscription offers the chosen model and that
  Reward Kit accepts its `reasoning_effort` parameter. A rejection is a model
  selection failure, not an authentication failure; never substitute silently.

## Subscription authentication

Credentials enter through the credential vault and named job roles. Do not put
OAuth material in `job_env`, task TOML, a command line, or a checked-in file.

- Claude Code reads the current keychain login at launch (or a deliberately
  minted setup token). Do not persist the short-lived access token in project
  configuration.
- Codex receives the whole local `auth.json` through the vault and materialises
  a mode-0600 login cache only when one does not already exist. Never pass only
  `tokens.access_token`, never set `CODEX_ACCESS_TOKEN` for a personal ChatGPT
  subscription, and never overwrite a cache Codex may have refreshed.
- Assert that `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` are absent for a
  subscription run.
- Never pass a short literal on a name matching
  `KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH`. In particular, do not pass
  `CLAUDE_FORCE_OAUTH=1`: Harbor treats the value as a secret and replaces every
  digit `1` in every collected artifact.

## Verifier truth table

| Situation | Stored result |
|---|---|
| Agent worked and failed criteria | real `0.0`, included in the mean |
| Agent produced no answer and changed nothing | deterministic `0.0`; do not call the judge |
| Judge, evidence extraction, or grading failed | exception; do not write a trustworthy reward |

Every verifier change proves both sides:

```
harbor run ... -a oracle -y   # must score 1.0
harbor run ... -a nop -y      # must score 0.0
```

An oracle pass alone cannot detect a judge grading the reference answer. Any
criterion carrying a judge error invalidates the aggregate. A pass with empty
evidence, or a zero with read-failure language, is a bug until disproved from
the trial artifacts.

## Artifact-first diagnosis

Read `trial.log`, `exception.txt`, agent output, `trajectory.json`, verifier
stdout, `reward.json`, and criterion details before changing code. Search for
actual credential errors and unexpected `[REDACTED]`; do not grep broadly for
the word `auth`. Check `docker system df` before diagnosing truncated archive
output as a task bug.

## Independent ticket review

The author finishes targeted tests and `make check`, commits the ticket branch,
and leaves the tree clean. The integrator then runs a separate Claude Code
session against the real diff:

```
claude -p --model opus --effort xhigh \
  --plugin-dir /Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor \
  --permission-mode dontAsk \
  "Review the current ticket branch against its ticket, CLAUDE.md, and base branch. Inspect the real diff. Report correctness, security, reliability, test, and scope findings with file and line evidence. Do not edit files."
```

Capture the transcript or structured output. Record every finding in the
ticket, including rebutted and deferred findings. After fixes, run the full
gate again. A self-review or a GPT peer review is useful but does not satisfy
the independent Opus/xhigh requirement.
