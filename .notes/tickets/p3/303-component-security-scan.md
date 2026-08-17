---
id: 303
title: Automated security scan for contributed components
spec: "§5.4 stage 2, §8.4h step 3, §8.4"
depends_on: []
estimate: M
---

## Context
§5.4 lists six checks a contributed MCP server must clear before it becomes a catalog app:
dependency and CVE scan, secrets scan, license check, declared-versus-actual network egress,
filesystem scope, and a manual read of the tool surface for destructive or exfiltrating
capability. §8.4h step 3 repeats the same list for the in-platform build path.

The schema already anticipates this precisely — `McpIntake` has one nullable boolean per check
(`services/api/src/ge_api/db/tables/catalog.py:316-322`), and its docstring says why: "so
'what has actually been checked' is queryable and a promotion that skipped the CVE scan is
visible rather than buried in prose." Nothing writes those columns. Today promotion would be a
human ticking six boxes with no evidence behind any tick, which is the failure mode the
columns were designed to prevent.

This ticket produces the evidence. 304 makes the decision on top of it.

## Scope
In:
- **A scanner over a pinned checkout.** Input is `(repo_url, source_commit)` — the pair
  `mcp_intake` already stores and uniquely constrains. Never a branch, never a tag: §5.4
  requires review to bind to bytes.
- **Dependency inventory and CVE lookup.** Produce a resolved dependency list per ecosystem
  the repo uses and match it against a vulnerability database. Record the database snapshot
  identity with the result — a scan whose CVE feed is unidentified cannot be re-interpreted
  later.
- **Secrets scan** over the checkout, including history if the clone carries it.
- **License detection**, resolving to the pair `catalog_apps` already models: `license` and
  `license_allows_commercial_redistribution` (`catalog.py:82-85`). §5.3 flags license
  compatibility for commercial redistribution as an unanswered curation question; this is
  where the answer gets recorded per component.
- **Egress observation, not declaration-reading.** Build the server, start it in a
  network-recording sandbox, exercise each declared tool, and diff observed hosts against
  declared. "Declared-versus-actual" is only meaningful against a run — a static grep for URLs
  is a different, weaker check and must not be labelled as this one.
- **Tool surface enumeration.** Connect over stdio, list tools, and write proposed
  `catalog_app_tools` rows (`catalog.py:143`). `is_destructive` is *proposed* by the scan and
  confirmed by a human — the table's docstring already says the manual read is the point.
- **Evidence storage.** A normalized findings child table per scan run (category B, no jsonb
  blob): finding kind, severity, locator, detail. The six `mcp_intake` booleans are derived
  from the findings, never hand-set.

Not in:
- The human decision, the promotion, and the signed rebuild (304).
- Reviewing *task bundles* — that is the §3.4 validity gate plus `harbor tasks check`, a
  different review with a different owner.
- Running this as a hosted continuous service. One-shot per intake, re-runnable.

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
severity; a server that contacts an undeclared host during tool exercise fails the egress
check; a scan cannot set `tool_surface_reviewed` (human-only — assert the scanner has no write
path to it); re-running a scan on the same commit produces the same verdicts.

```
psql -U ge -d ge -c "select repo_url, dependency_scan_passed, secrets_scan_passed, license_check_passed, declared_egress_matches_actual from mcp_intake"
```
shows populated booleans rather than NULLs for a scanned intake.

## Spec gap
Two things §5.4 does not say, both of which a reviewer would otherwise have to decide ad hoc:

1. **What severity blocks.** Proposal: any critical or high CVE with a fix available blocks;
   medium and below are recorded and shown to the reviewer. Any secret hit blocks
   unconditionally. A license incompatible with commercial redistribution blocks promotion but
   does *not* block task-scoped use (§5.4 stage 1 is unreviewed by design).
2. **Whether a scan expires.** Proposal: a scan is valid for the commit it ran against, full
   stop, and a promotion older than 90 days re-scans before the app is rebuilt. Vulnerability
   databases move; the commit does not.

Both belong in SPEC §5.4 once agreed.

## Notes
- The unique constraint `(repo_url, source_commit, scope)` on `mcp_intake`
  (`catalog.py:284`) is what makes "a new upstream release re-enters review" (§5.4) mechanical
  rather than a policy people remember.
- Scans must run under the same containment as everything else that executes contributor code
  — reuse 305's sandbox rather than shelling out on the API host. Exercising a tool surface
  *is* running arbitrary code.
