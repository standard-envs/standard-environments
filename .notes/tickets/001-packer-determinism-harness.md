---
id: 001
title: Pin bundle-packer determinism with an executable harness
spec: "§2, §5.3d, D15, D11"
depends_on: []
estimate: S
---

## Context
Two corpus ingests 31 minutes apart produced different digests for the same 50 tasks, and
the first suspicion was our packer. Root-causing it (see 003) showed the packer is stable
and the corpus moved underneath a stale manifest — but nothing in the repo *proves* the
packer is stable, so the same ambiguity will cost the same investigation next time. This
ticket makes stability a property the test suite asserts rather than a belief.

## Scope
In:
- A test that hashes the same tree twice via `harbor_content_digest` and asserts equality.
- A test that copies a tree to a second path with different mtimes, different file
  permissions (umask 077 vs 022), different directory-creation order, and a different
  parent path, then asserts the Harbor digest and the `archive_dir` bytes are identical.
- A test that a hardlinked duplicate file inside one bundle does not change the digest
  (the apex corpus hardlinks shared world files; `tarfile.gettarinfo` emits `LNKTYPE`
  entries for repeat inodes, so this is a real branch).
- A test that a transient artifact appearing between two hashes (`__pycache__/x.pyc`,
  `.DS_Store`) does not change the digest when the bundle has no `.gitignore`, **and a
  test that it does when the bundle has a `.gitignore` that omits those patterns** — that
  asymmetry is currently live behaviour and must be an assertion, not a surprise.

Not in:
- Changing the digest algorithm. It matches Harbor today (`test_digest_matches_harbors_own`).
- Anything about the corpus manifest — that is 003.

## Acceptance
```
cd /Users/djb/Projects/general-environments
uv run pytest services/api/tests/test_bundles.py packages/ge-core/tests/test_local_storage.py -q
```
must report all passing, and must include named tests
`test_harbor_digest_is_stable_across_repeated_hashing`,
`test_harbor_digest_ignores_mtime_mode_and_path`,
`test_harbor_digest_ignores_hardlink_aliasing`, and
`test_gitignore_replaces_default_ignores` (the last asserting `__pycache__` **is** hashed
when a `.gitignore` exists that does not list it).

Also, on the real corpus:
```
uv run python - <<'PY'
from pathlib import Path
from ge_api.services.bundles import harbor_content_digest
d = Path("/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks/cw134-aditi-01")
a, b = harbor_content_digest(d), harbor_content_digest(d)
assert a == b, (a, b)
print("stable:", a)
PY
```
must print `stable: sha256:0bee8533c1334bbbc2a1598ee1f49f8be72a7811d1ec5624c1e12e4270b46b91`
(the digest of the tree as it stands after the 2026-08-17 test-harness edit).

## Notes
- Digest implementation: `services/api/src/ge_api/services/bundles.py:105` (`collect_hashed_files`)
  and `:155` (`harbor_content_digest`). Note it hashes *file contents only* — mtimes cannot
  affect it, which is why the mtime test is a regression guard rather than a fix.
- Archive packer: `packages/ge-core/src/ge_core/adapters/local_storage.py:151` (`_pack_dir_into`).
  Every known nondeterminism source is already pinned there (sorted entries, `mtime=0`,
  uid/gid 0, normalized mode, gzip header `mtime=0`, and the `_HashingWriter.name` trap at `:41`).
- The `.gitignore`-replaces-defaults behaviour is `bundles.py:127-133`: a bundle carrying its
  own `.gitignore` loses `_DEFAULT_IGNORES` entirely. No apex task has one today
  (verified), so it is latent, not active.

## Review

- **Ticket defect found by the failing test, corrected.** The scope said a bundle shipping a
  `.gitignore` that omits `__pycache__` gets its bytecode hashed. True, but only *inside a
  hashed directory*: `collect_hashed_files` restricts to three root files and the
  `environment/ tests/ solution/ steps/` trees (`bundles.py:101-102`) **before** the ignore
  spec is applied. Written as specified, the test placed `__pycache__` at the bundle root,
  where it is outside the hashed set entirely — it would have passed for the wrong reason and
  asserted nothing about the ignore rules. Both tests now place the artifact under `steps/`.
- Path-scoping happens before ignore filtering. Worth stating in the module docstring; not
  done here because it widens the diff beyond this ticket (deferred, low priority).
