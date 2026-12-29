---
type: adr
title: "ADR-0033: A Hand-Written llms.txt on the Public Site"
description: "The public site serves /llms.txt as a committed, hand-written file that describes the product and every feature; the PR that changes a feature updates it under In-app docs rule 1."
resource: "landing/public/llms.txt"
tags: [adr, landing, llms-txt, docs]
timestamp: "2026-12-11"
status: deprecated
sources:
  - "landing/src/pages/llms.txt.ts"
  - "landing/wrangler.jsonc"
  - "landing/tests/landing-build.test.mjs"
  - "CLAUDE.md"
related:
  - "okf/adrs/adr-0113-generated-short-llms-txt.md"
  - "okf/runbooks/main-vm.md"
links:
  - "https://linear.app/standard-environments/issue/STA-565"
  - "https://linear.app/standard-environments/issue/STA-855"
  - "https://linear.app/standard-environments/document/sta-565-plan-a-hand-written-llmstxt-that-describes-every-feature-2fc7dd94ac7d"
---

# ADR-0033: A Hand-Written llms.txt on the Public Site

## Status

Superseded on 2026-12-29 by [ADR-0113](adr-0113-generated-short-llms-txt.md) ([STA-1811](https://linear.app/standard-environments/issue/STA-1811)).
Originally accepted for [STA-565](https://linear.app/standard-environments/issue/STA-565) on 2026-12-11,
taking the six recommendations in its plan document.

## Context

An agent asked about Standard Environments can read only the public site. The app and its
in-app guides need a sign-in, so a list of public pages tells it almost nothing about what the
product does. The good llms.txt files we read (llmstxt.org's spec, Braintrust, Vercel, Modal,
OpenAI and others) say what the product is and when to use it before any link, and define their
terms.

## Decision

`landing/public/llms.txt` is a committed Markdown file written by hand, following llmstxt.org:
an H1, a `>` summary, prose on access and on Harbor, an H3 per feature area, then H2 link lists
for the public pages and Harbor's documentation. Astro copies it into the build, and the Worker
does not run for it, since `run_worker_first` names no `/llms.txt`. It leaves out internal hosts,
money, this repo's tooling, and limits or button-by-button steps. Of the tools only admins can use,
it describes just the benchmark builder and Task QA, each saying it stays admin-only until an admin
opens it to everyone. The public pages list includes the CLI reference at `/docs/cli/`.
The team section distinguishes Harbor task collections from launcher
packages and names the manifest field for local overrides. It shows where to
set a model or reasoning level in a CLI experiment that keeps the agent's command.
It also describes the explicit package selection on the benchmark API.
There is no `llms-full.txt`.

In-app docs rule 1 in `CLAUDE.md` keeps it current: the PR that changes a feature updates this
file when the change alters what it says.

## Alternatives considered

- Generate it at build time from each page's title and description: the result is a page list
  that never says what the product does.
- Generate it from the in-app guides: they are written for a signed-in user, with limits and
  steps that go stale, and they describe admin tools this file leaves out.
- A test comparing guide titles with the file: Code rule 14 rules out a check nobody asked for.

## Consequences

The file goes stale only when a feature PR skips the rule. One test checks that the build ships
it headed by the site name. Another checks that every claim in it that a task runs under stock
`harbor run` also names the exception: a task that relies on a change the platform has made to
Harbor. Open Code Review's exit 78 and alert-triage's `HARBOR_AGENT_EXCEPTION` are two such
changes, which only the fork has (2026-12-11).

Its Blog and feed links assume a published post, though every page's own blog links follow
`hasPublicBlog()`. The change that unpublishes the last post removes them from this file; no test
checks this, for the Code rule 14 reason above.
