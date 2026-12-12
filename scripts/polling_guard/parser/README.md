# Polling JavaScript lexical parser

This package supplies lexical facts only. It does not identify polling sites or
prove polling is absent. The Python adapter accepts explicit JS, JSX, TS, TSX,
or Astro modes and runs one finite Node process for a batch of source documents.
Its immutable results retain the original source, offset-preserving code and
comments-only views, owner spans, lexical bindings, executable fragments and
manual-review ranges. Offsets are half-open Python Unicode character positions.

Put Bun at the repository's `.bun-version` release on `PATH`, with the
repository's `.nvmrc` Node on `PATH` or installed through mise, then run:

```sh
sh scripts/polling_guard/parser/setup.sh
```

With both installed through mise but not on `PATH`, run it as
`mise exec "node@$(cat .nvmrc)" "bun@$(cat .bun-version)" -- sh scripts/polling_guard/parser/setup.sh`.

Setup installs from the frozen `bun.lock` with lifecycle scripts disabled, under
`bunfig.toml`'s isolated layout and 14-day release age. It then records
`node_modules/.bun-install-receipt.json` with `python3`: hashes of `package.json`,
`bun.lock` and `bunfig.toml`, and each direct package's installed version, refused
off its exact pin. The gate reinstalls when the receipt no longer matches. When
`node_modules` exists but a direct package is missing or off its pin, setup adds
`--force`: Bun's plain frozen install left a replaced manifest in place, and the forced
one restored it from an intact cache. Setup checks direct package manifests, not
individual payload files. After an in-place edit that also changed Bun's hardlinked
cache copy, forced installs left the damaged version installed, so setup withholds the
receipt. The runtime does not install packages or fall back
to another checkout. Missing dependencies, parser failures and the Astro loader's
incompatible strict native version check fail visibly. Dynamic or unknown Astro
script types are reported for manual review; callers must inspect those ranges
before drawing conclusions.
Executable self-closing scripts and scripts nested inside Astro expressions also
require manual review. Astro frontmatter
and each server expression are parsed separately: bindings and references across
those fragments are not resolved as a single module and require manual review.
Explicit `.cjs` and `.cts` paths use script scope; other paths use module scope.
