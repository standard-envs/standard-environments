---
type: adr
title: "ADR-0087: A CLI may be offered to external plugins only"
description: "A pinned CLI row can say that only an external plugin's runner installs and runs it. OpenCode and Pi are the first two, offered on the Open Code Review card."
tags: [adr, plugins, code-review, cli]
timestamp: "2026-12-22"
status: stable
related:
  - "okf/architectures/code-review-plugin.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/security-threat-model.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1427"
---

# ADR-0087: A CLI may be offered to external plugins only

## Status

Accepted on 2026-12-22 for [STA-1427](https://linear.app/standard-environments/issue/STA-1427).

## Context

A plugin card offers the CLIs whose row in `pinned_clis.toml` says how to run a plugin
(`[cli.run]`). One list served every card, and the app's images install every CLI on it. The
Open Code Review card is for an external plugin: a review runner installs the picked CLI and
runs it, and the app only stores the pick. Adding OpenCode and Pi to the one list would have
put two more CLIs in the app's images and offered them to plugins that have never run on them.

## Decision

1. **One flag on the row.** `external_only = true` in `[cli.run]` means that only an external
   plugin's runner installs and runs the CLI. The row still holds its version, arguments, key
   variable, model config and trace paths. The review tool carries no `ge-core`, so its files
   repeat the version, arguments and trace paths.
2. **Who is offered it.** Cards, saves and launches read the flag with the plugin's own
   `external`. An external plugin may be offered the CLI when its manifest names it. A plugin
   the app runs never is, and a pick of one is refused.
3. **What the row pins.** A version and no download. The review tool's `runners.toml` row
   installs that version from npm. Tests hold that row's version and arguments, and the trace
   paths in Open Code Review's `agent-cli.toml`, equal to the pinned ones. No test compares
   the session command in `agent-cli.toml`, which sets more variables than the row.
4. **Credentials.** OpenCode and Pi take an API key through the gateway or a CLI API proxy.
   Neither takes a sign-in.
5. **Effort.** Harbor types OpenCode's effort as any text, so its row lists the levels the
   card offers (`efforts`). The run form does not read that list.

## Alternatives

- **Offer both CLIs to every plugin.** The plugin image would carry two more CLIs, and each
  in-app plugin would need its own proof on them.
- **Name the two CLIs in the card's code.** The next CLI would need another code edit.
- **Offer them on the Code Review card too.** That team counts a review only when the CLI's
  own session record proves which model ran. It has no reader for either CLI's record.

## Consequences

- Moving OpenCode or Pi to a new version means changing two files, and the test fails until
  both agree.
- An in-app plugin that wants either CLI needs a pinned download, a place in the plugin image
  and the flag removed.
