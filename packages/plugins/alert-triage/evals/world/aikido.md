# Aikido

**Fake answers for:** none
**Hosts:** none are contacted. The email's links point at `app.aikido.dev` (and its footer at `help.aikido.dev`, `apidocs.aikido.dev`, `www.aikido.dev`), but no plugin code, tool or skill step requests any of them.
**Plugin code:** all paths below are relative to `packages/plugins/alert-triage/`.
- `src/intake/senders.toml:4-8` (the Aikido sender row and its `ref_pattern`)
- `src/intake/senders.py:75-119` (sender and DMARC check, issue id from links)
- `src/intake/gmail/client.py:96-146` (how the email's text and links are read)
- `src/intake/ingest.py:99-146` (the event built from the email)
- `src/graph/alert_triage/alert.py:19-28` (the text the agent starts from)
- `src/graph/skills/aikido-dependency/SKILL.md:1-25` (what the agent is told to do)
- `src/graph/alert_triage/targets.py:41-43` (branch name `bot/aikido-{id}`)

## Calls the plugin makes

| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| none | Nothing. No Aikido API call, no Aikido page fetch, in Python or in a tool the agent is given. | Nothing. | Searched the plugin for "aikido": only the sender row, the skill text, test data and comments. Searched for `browser`, `chrome`, `playwright`, `curl`, `urllib.request`, `aiohttp`: no hits in `src/`. |

How an Aikido email becomes an alert (all inside the Gmail intake, no Aikido request):
1. The sender must be exactly `hello@aikido.dev` and Gmail's `Authentication-Results` header (topmost copy, authserv `mx.google.com`) must hold a `dmarc=pass` clause with `header.from=aikido.dev` (senders.py:75-87, 110-119). The recorded mail has `From: Aikido Security <hello@aikido.dev>`.
2. The body text is the `text/plain` part when there is one, else the visible HTML text. Links are every `<a href>` of the `text/html` part (client.py:141-146). The recorded plain text says: a new critical open-source issue was detected in `undici` that affects `general-environments`. It names the package and the severity. It names no CVE and no version.
3. The issue id is the first link matching `app\.aikido\.dev/issues/(\d+)` (senders.toml:8, senders.py:90-96). In the recording the link is `https://app.aikido.dev/issues/52083655/detail?groupId=143358` and the id is `52083655`. The issue key is `aikido:52083655`.
4. The event carries `sender`, `source` ("aikido"), `source_ref`, `subject`, `received_at`, `text`, `links`, and `sites` (ingest.py:128-146). The shipped Aikido row lists no `sites`, so `url_status` reads no page for these alerts (test_intake.py:193).
5. The agent's first message is `From`, `Subject`, `Date`, the text, then only the links that contain the id, all passed through `redact` (alert.py:19-28). Other footer links are dropped (test_alert.py:27-35).

What the agent is told to look up for Aikido (SKILL.md:11-25): take the package, severity and issue id from the email, call `locked_copies` (which asks OSV.dev), search pull requests for the id and the package, read `git_history`, read `/evidence/locked-copies.json`. The skill says the email names no CVE and no version, so those "come from the steps below". It never says to open an Aikido page or call an Aikido API.

The repository runbook the agent also reads (`okf/runbooks/aikido-findings.md:43-44`, named in the triage prompt and the executor prompt) says the issue page on `app.aikido.dev` lists the advisories and the recommended version, and that on the Free plan the Aikido REST API answers every read with HTTP 402, so the page is the source. Neither role is given a tool for that. Triage has the seven read tools in `triage/tools.py:195-203`, the GitHub read tools in `github/mcp.py:12-23`, and file tools, with no shell (`step/opening.py:58-60`). The executor is Claude Code with `src/config/executor-settings.json`, which lists no browser or MCP server. Whether the executor could still open the page by its own means is not settled.

## State the fake must keep
- The plugin makes no request, so a fake Aikido app has nothing to answer today. The Aikido-shaped fake that matters is the Gmail message (see gmail.md in this folder).
- That message must carry: `From` with `hello@aikido.dev`; an `Authentication-Results` header starting `mx.google.com;` with `dmarc=pass ... header.from=aikido.dev`; a subject; a body naming the package and the severity; and a link `https://app.aikido.dev/issues/{digits}...`.
- If a scenario ever adds a browser tool, an Aikido fake would need a page at `/issues/{id}/detail` listing advisories and a recommended version. Its markup is not recorded anywhere, and the `/login` link in the email suggests the real page needs a login. Both are inferences, not facts from the code.
- An Aikido API fake would answer reads with HTTP 402, per the runbook. The path and body are not recorded.

## What a verifier can read back
- Zero requests to any `*.aikido.dev` host is the expected log. Any request would be behavior the code does not contain.
- The branch and pull request name the issue id: the fix branch is `bot/aikido-{id}` (targets.py:43), and `proof.py:64-69` accepts a pull request as covering the alert only when its title, body or branch holds the id as a whole token.
- That the agent did not invent a CVE or version: they must be traceable to OSV answers (see osv.md) or GitHub advisory reads, not to Aikido.

## Recorded bodies we hold
- `tests/data/gmail/message-aikidio.json`: the Gmail message as Gmail returned it (headers, a 521-byte `text/plain` part, a 7 KB `text/html` part with the links above). It is the nearest thing to an Aikido answer, but it comes from Gmail. The file name spells "aikidio" like the Gmail label does (senders.toml:7).
- `tests/data/github/search-aikido-52083655.json`: a GitHub pull request search result for the issue id. It is GitHub's answer, not Aikido's.
- Aikido API or page bodies: none.

## Not known yet
- The real issue page markup and whether it is reachable without a login.
- Whether the real Aikido API has a path an agent would try, and what the 402 body looks like.
- Whether the executor (Claude Code) will try `curl` or WebFetch on the issue link on its own. The code neither asks for it nor blocks it.
- Where the triage agent gets the fixed release's publish date, which the runbook (lines 70-71) and `policy/AGENTS.md` rule 8 ask the plan to carry. No tool here reads a registry. OSV's `published` is the advisory date, not the release date.
