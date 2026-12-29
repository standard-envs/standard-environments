# Polling JavaScript lexical parser

This package supplies lexical facts only. It does not identify polling sites or
prove polling is absent. The Python adapter accepts explicit JS, JSX, TS, TSX,
or Astro modes and runs one finite Node process for a batch of source documents.
Its immutable results retain the original source, offset-preserving code and
comments-only views, owner spans, lexical bindings, executable fragments and
manual-review ranges. Offsets are half-open Python Unicode character positions.

Put the repository's `.bun-version` release of Bun and `python3` on `PATH`.
Use the Node version in `.nvmrc` on `PATH` or install it through mise.
From the repository root, run

```sh
sh scripts/polling_guard/parser/setup.sh
```

Setup checks both versions and runs a frozen install with lifecycle scripts
disabled. The [Bun policy](../../../okf/adrs/adr-0118-bun-package-manager.md)
uses an isolated layout and a seven-day release age.

The hook and pytest reuse an installation when its schema 1 receipt in
`node_modules/.bun-install-receipt.json` matches the SHA-256 hashes of
`package.json`, `bun.lock` and `bunfig.toml` and the required direct packages'
names and versions. Setup adds `--force` if an existing tree has a missing,
unreadable or mismatched direct manifest. It clears the old receipt before
installation and records a new one after checking the installed pins.
This check cannot detect damage to other files under an intact manifest.

The runtime does not install packages or fall back
to another checkout. Missing dependencies, parser failures and the Astro loader's
incompatible strict native version check fail visibly. Dynamic or unknown Astro
script types are reported for manual review; callers must inspect those ranges
before drawing conclusions.
Executable self-closing scripts and scripts nested inside Astro expressions also
require manual review. Astro frontmatter
and each server expression are parsed separately: bindings and references across
those fragments are not resolved as a single module and require manual review.
Explicit `.cjs` and `.cts` paths use script scope; other paths use module scope.
