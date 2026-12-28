---
type: adr
title: "ADR-0103: Save owner service choices on plugin cards"
description: "External own-picks plugins declare service credential slots that store owner vault references separately from model roles."
tags: [adr, plugins, vault, linear, zero]
timestamp: "2026-12-26"
status: stable
related:
  - "okf/adrs/adr-0102-service-credentials-in-vault.md"
  - "okf/architectures/run-analysis-plugin.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1664"
  - "https://linear.app/standard-environments/issue/STA-1620"
---

# ADR-0103: Save owner service choices on plugin cards

## Context

An owner can save a Linear key in the vault and select it for Workflow refinement. A model pick is tied to a harness and gateway route. A service slot needs a vault reference and a way to distinguish a deleted key from an explicit clear.

## Decision

An external plugin with `own_picks` can declare `[[service_credentials]]`. The vault registry supplies its provider and supported kinds. Workflow refinement declares one slot, **Linear key**. The current card access rules apply. Each operator, including an admin, sees and changes their own choice.

The existing Settings PUT routes accept `service_credential_picks`. An absent slot leaves its choice alone. A UUID selects the caller's credential if its provider and kind match and its vault health permits use. Null clears the slot. With the map present, a request writes just the model roles it names and changes the admin switch only when it sends `launch`. Requests from older clients continue to replace their model settings without writing service choices.

`user_plugin_credentials` holds a row per owner, plugin and slot. Clearing deletes the row. Deleting the credential sets the reference to null, and revoking it leaves the UUID while removing the key from live vault queries. The picker displays a saved reference absent from the usable vault list as unavailable and never picks a replacement automatically.

REST reads the caller's references. The `plugins.serviceCredentials` Zero query filters by token owner and publishes four columns for the same join. The vault retains the key material. The workflow's Linear issue list stays editable independent of this selection.

For [job access](adr-0092-refinement-job-admission.md), the owner must still have
the same usable Linear credential and secret version selected as at first planning.
Replacing the secret leaves the credential ID unchanged but stops the round from
using the replacement. Clearing the choice stops access while it is clear.
