---
id: 303
title: The security scan — the six §5.4 checks, each with evidence behind it
spec: "§5.4 stage 2, §8.4h step 3, §8.4"
depends_on: [302]
estimate: M
---

## Context
§5.4 lists six checks a contributed MCP server must clear before it becomes available to
anyone but its author: dependency and CVE scan, secrets scan, license check, declared-versus-
actual network egress, filesystem scope, and a manual read of the tool surface for destructive
or exfiltrating capability. §8.4h step 3 repeats the list for components built in-platform.

The schema anticipated this precisely — `McpIntake` has one nullable boolean per check
(`services/api/src/ge_api/db/tables/catalog.py:316-322`), and its docstring says why: "so
'what has actually been checked' is queryable and a promotion that skipped the CVE scan is
visible rather than buried in prose." Nothing writes those columns. Today promotion would be a
human ticking six boxes with no evidence behind any tick, which is the exact failure mode the
columns exist to prevent.

This ticket produces the evidence. 304 puts a human in front of it, 305 acts on the decision.

## Scope
In:
- **A scanner over a pinned checkout.** Input is `(repo_url, source_commit)` — the pair
  `mcp_intake` already stores and uniquely constrains. Never a branch, never a tag: §5.4
  requires review to bind to bytes, and a branch that moves after review is a promotion of
  something nobody read.
- **Dependency inventory and CVE lookup**, per ecosystem the repo uses, recording the
  vulnerability-database snapshot identity alongside the result. A scan whose CVE feed is
  unidentified cannot be re-interpreted six months later, which is when it matters.
- **Secrets scan** over the checkout, including history if the clone carries it.
- **License detection**, resolving to the pair `catalog_apps` already models: `license` and
  `license_allows_commercial_redistribution` (`catalog.py:82-85`). §5.3 lists license
  compatibility for commercial redistribution as an open curation question; this is where it
  gets answered per component instead of per anxiety.
- **Egress observation, in 302's sandbox.** Build the server, start it, exercise each declared
  tool, and diff observed and attempted destinations against declared. Blocked attempts count
  as findings — a server reaching for a host it never declared is the same signal whether or
  not the sandbox let it through.
- **Filesystem scope observation.** Record what the server reads and writes outside its own
  tree during tool exercise. §5.4 names filesystem scope as a check and the schema stores it as
  free-text notes (`filesystem_scope_notes`); give the reviewer observed paths to write those
  notes *from*.
- **Tool surface enumeration.** Connect over stdio, list tools, and write proposed
  `catalog_app_tools` rows (`catalog.py:143`). `is_destructive` is **proposed** by the scan and
  confirmed by a human — the table's docstring already says the manual read is the point, and
  the scanner must have no write path to `tool_surface_reviewed`.
- **Evidence storage.** A normalized findings child table per scan run (category B, no jsonb
  blob): finding kind, severity, locator, detail, and which check it belongs to. The six
  `mcp_intake` booleans are **derived** from findings, never hand-set.
- **Re-runnable and comparable.** Re-scanning the same commit against a newer CVE feed produces
  a new scan run, not an overwrite, so "this was clean in March and is not now" is a query.

Not in:
- The reviewer's surface and decision (304); promotion and rebuild (305).
- The sandbox (302).
- Reviewing *task bundles* — that is the §3.4 validity gate plus `harbor tasks check`, a
  different review with a different owner and a different failure mode.
- Continuous re-scanning on a schedule. One-shot per intake, re-runnable on demand; 306 decides
  when a re-scan is required.

## Acceptance
```
uv run python -m ge_api.cli component scan --repo <url> --commit <sha>
```
prints a per-check verdict, writes a scan run with its findings, and sets the derived booleans
on the intake row.

```
uv run pytest services/api/tests/test_component_scan.py -q
```
passes, including: a fixture repo with a planted secret fails the secrets check and names the
file; a fixture repo pinning a known-vulnerable dependency fails the CVE check at the expected
severity; a server contacting an undeclared host during tool exercise fails the egress check
and the finding names the destination; the scanner cannot set `tool_surface_reviewed`; two
scans of the same commit with the same feed snapshot produce identical verdicts; a second scan
run is added rather than replacing the first.

```
psql -U ge -d ge -c "select repo_url, dependency_scan_passed, secrets_scan_passed, license_check_passed, declared_egress_matches_actual from mcp_intake"
```
shows populated booleans rather than NULLs for a scanned intake.

## Spec gap
**§5.4 names six checks and sets no bar for any of them.** Two decisions that would otherwise
be made differently by every reviewer:

1. **What blocks.** Proposal: any critical or high CVE with a fix available blocks; medium and
   below are recorded and shown. Any secret hit blocks unconditionally. A license incompatible
   with commercial redistribution blocks *promotion* and not private use — §5.4 stage 1 is
   unreviewed by design and P1 owns it.
2. **Whether a scan expires.** Proposal: a scan is valid for the commit it ran against, and a
   promotion decision resting on a scan older than 90 days re-scans first. Vulnerability
   databases move; the commit does not.

Both belong in §5.4 once agreed.

## Notes
- The unique constraint `(repo_url, source_commit, scope)` on `mcp_intake` (`catalog.py:284`)
  is what makes §5.4's "a new upstream release re-enters review" mechanical rather than a rule
  people remember.
- P1 creates the `task_scoped` intake rows when a contributor adds a server by GitHub URL. This
  ticket reads those rows; it does not create them, and it must not treat their existence as a
  request for review.
- Everything that executes contributor code goes through 302. If any check here shells out on
  the API host, that is the bug this wave was written to prevent.
