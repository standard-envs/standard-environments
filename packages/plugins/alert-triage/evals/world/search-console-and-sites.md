# Google Search Console alerts and the public site pages they name

**Fake answers for:** none
**Hosts:** no Google host. The plugin has no Search Console or Webmasters API call (searching the plugin for "searchconsole" and "webmasters" finds nothing, tests included). The only outside requests are plain HTTP(S) GETs to the site hosts listed on the alert source's row, for example `standardenvs.com` and its subdomains.
**Plugin code:** all paths below are relative to `packages/plugins/alert-triage/`.
- `src/graph/alert_triage/web/__init__.py:35-119` (the fetches: `_get` 51-70, robots 72-93, `status` 95-119)
- `src/graph/alert_triage/triage/tools.py:166-178` (the `url_status` tool and its evidence file)
- `src/graph/alert_triage/triage/proof.py:80-120` (how `already_fixed` for a site is proven from the evidence)
- `src/graph/alert_triage/triage_run.py:100` (client built with `sites=event.get("sites", [])`)
- `src/intake/senders.py:36`, `src/intake/ingest.py:143`, `src/intake/sources.py:90-96` (where `sites` comes from)
- `src/graph/skills/search-console/SKILL.md:6-34` (what the agent is told to check)

## Calls the plugin makes

| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| GET the URL the agent passes to `url_status` | Sent to the host's resolved IP, not the name: URL netloc replaced by the first resolved address (`[v6]` in brackets), same path and query. Headers `Host: {hostname}[:port]` and `User-Agent: alert-triage-url-check`, plus httpx defaults. For https, TLS server name (SNI) is the hostname. Redirects are not followed. Timeout 20 s. No cookies, no auth. | Status code (any value is accepted). `Location` (joined to the URL). `X-Robots-Tag`. `Content-Type`: only when it contains `html` and status is 200, the body is read for the first `<link ... rel=canonical>` `href` and every `<meta name="robots"\|"googlebot" content=...>` (values joined with `, `). Attribute values must be quoted. | `src/graph/alert_triage/web/__init__.py:99` (page), `:51-70` (`_get`), `:102-118` (parse) |
| GET `{scheme}://{netloc}/robots.txt` | Made after the page request, once per `url_status`. Same pinned-IP method, only `Host` set by the plugin (no plugin User-Agent, so httpx's default). On a 301, 302, 307 or 308 with `Location`, it follows up to 5 redirects, each hop re-checked against the site list and the public-address rule. | Status, `Location`, and the body when 200. Result: 4xx other than 429 gives allowed (no file); 200 with a `*` or `$` rule gives unknown; 200 otherwise is parsed with Python's `RobotFileParser` and asked `can_fetch("Googlebot", url)`; 429, 5xx, other statuses, a 6th redirect, or any transport error give unknown. | `src/graph/alert_triage/web/__init__.py:72-93` |

Refused before any request (web/__init__.py:54-66): a scheme other than http or https, a host that is not a listed site or a subdomain of one, a name that does not resolve, or any resolved address that is not public (`ipaddress.is_global` false). These raise `WebError`. A transport failure on the page request raises `WebError("<url> did not answer: <ExceptionName>")` (web/__init__.py:99-101). The agent reads both as tool error text (tools.py:23-37).

"Googlebot" is never a User-Agent here. It is only the name the robots.txt rules are matched against.

The answer the agent sees, and the evidence row, is one dict: `url`, `status`, `location`, `x_robots_tag`, `googlebot_allowed` (true, false or null), and, only for a 200 HTML page, `canonical` and `robots` (null when absent). `url_status` writes it to `evidence/url-checks.json` keyed by the exact URL string the agent passed (tools.py:171-177).

How the evidence is used (proof.py:97-115): a site-is-as-intended `already_fixed` stands only if the decision lists `urls`, has no `packages`, every listed host appears in the alert text, every URL on those hosts that the alert text names is among the listed URLs, every listed row has `googlebot_allowed` true, at least one row is indexable (200, `canonical` unset or equal to its own `url`, no `noindex` or `none` in `robots` or `x_robots_tag`), and every row is that page or redirects or names a canonical that is one. Otherwise the verdict is changed to `real`.

## State the fake must keep
- Read-only: every call is a GET.
- Per host and path: status, `Location`, `Content-Type`, `X-Robots-Tag`, and an HTML body with `<link rel="canonical" href="...">` and any `<meta name="robots" ...>`. For an "intended" scenario: `http://` and `www.` forms answer 301 to the https apex, and the apex answers 200 HTML naming itself canonical (strings must match the URL the agent passed exactly, for example `https://standardenvs.com/`).
- A `/robots.txt` per host, or a 404 (which reads as allowed). The recorded file has comments only and no rules.
- Name resolution to public addresses. The plugin refuses any host that resolves to a private, loopback or link-local address, so the faked site names must resolve to globally routable addresses (the tests use `104.21.32.1`). It connects to that address with SNI and `Host` set to the name, so the fake must serve the site over TLS under that name and be trusted by the process (see below).
- The alert source row must list the site in `sites`. The shipped `senders.toml` has no Search Console row and no `sites` on any row (test_intake.py:193), so a scenario sets them on a stored row such as the fixture in test_sources.py:185-191 (`sc-noreply@google.com`, `issue_pattern "^(.+)$"`, `ignored_subjects ["Monitor the Google Search traffic"]`).
- The Gmail side must supply the notice: subject like "New reasons prevent pages from being indexed on site standardenvs.com" and a body naming the reasons and example URLs. Search Console has no `source_ref`, so every link in the mail reaches the agent (alert.py:23-26).

## What a verifier can read back
- Every URL the email names has a GET with User-Agent `alert-triage-url-check` (SKILL.md:11-14). A missing one means that URL was not checked, and `proof.py:108-109` would then refuse a no-change verdict.
- The `http://`, `www.` and `https://` forms of the home page were fetched (SKILL.md:13-14).
- Each page GET is followed by a `/robots.txt` GET with the default httpx User-Agent.
- Requests for a host outside `sites` never arrive, because the plugin refuses them first. A refused host is seen only in the agent's tool error, not in the fake's log.
- The `Host` header and SNI on each request carry the hostname the agent chose.

## Recorded bodies we hold
- `tests/data/web-robots-standardenvs.txt`: the standardenvs.com apex robots.txt as served on 2026-11-10, Cloudflare's managed text. 24 lines, all comments, no rules. Answers `GET /robots.txt`.
- `tests/data/gmail/message-metadata-search-console.json`: the Gmail metadata of one Search Console mail (headers and snippet only, no body). Not an answer from a site.
- Page and redirect answers are inline in `tests/test_web.py:12-25` and `tests/test_triage_tools.py:241-247`: a 301 to `https://standardenvs.com{path}`, and a 200 HTML page with `<link rel="canonical" href="https://standardenvs.com/">`. No file holds a recorded page.

## Not known yet
- The body text of a real Search Console notice. Only headers and a snippet are recorded, so the reason names and URL list format in the email are unconfirmed.
- Whether the sandbox lets the triage process resolve and reach the fake. The plugin passes `SSL_CERT_FILE` to child processes (layout.py:4) and the GitHub MCP code mentions "the eval's world CA" (github/mcp.py:37), but nothing shows how the page client's TLS trust or DNS is set up in the world. httpx default trust and proxy handling are assumed, not seen.
- The exact httpx default headers on the wire (version string, Accept-Encoding). The plugin does not set them.
- The `sites` value a real Search Console row carries in production. Only a test fixture shows the row.
