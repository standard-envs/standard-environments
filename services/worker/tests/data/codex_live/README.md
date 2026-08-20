# Sanitized Codex live-log fixture

`native.jsonl` and `trajectory.json` are the complete structurally scrubbed
pair from the real Harbor 0.21 trial documented by ticket 105:

`jobs/2026-08-17__15-02-20/world425-jrf-01__PPELNM2` in the external Harbor
datasets checkout.

Source provenance:

- native SHA-256: `9271f5147600b4a6a22d05c419f0c6206952db35420cf9945e03085cbcb64cfc`
- ATIF SHA-256: `8d904f16ac2d4afb8b6f8703af96e806af736d6429eede8d3a890441cf5b6b7a`
- scrubbed native SHA-256: `04e7ae9f2f799273d2672f2b96d54dc8872cd25c1cfc9c61627213774a6b5525`
- scrubbed ATIF SHA-256: `18094c2fb9d27f612b1a6208d811f66270cfd0b68d40f50a10156751c3d152fc`

The fixture retains all 269 native records, their exact record-kind order and
nesting, the `gpt-5.4-mini` model, token counters, timestamps, and all 39 ATIF
steps (1 system, 2 user, 36 agent). The ATIF step extras, tool-call topology,
observations, and metrics remain structurally present.

Scrubbing preserves only structural enum/version/model/timestamp strings. All
task and user content, identifiers, paths, tool names, arguments and results,
reasoning content, observations, encrypted material, and other arbitrary
strings were replaced with deterministic synthetic placeholders. Claimed ATIF
fields were regenerated from the scrubbed native capture so the checked-in
pair still proves the live conversion rather than carrying original content.
