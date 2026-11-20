# Polling JavaScript lexical parser

This package supplies lexical facts only. It does not identify polling sites or
prove polling is absent. The Python adapter accepts explicit JS, JSX, TS, TSX,
or Astro modes and runs one finite Node process for a batch of source documents.
Its immutable results retain the original source, offset-preserving code and
comments-only views, owner spans, lexical bindings, executable fragments and
manual-review ranges. Offsets are half-open Python Unicode character positions.

Put pnpm on `PATH`, with version 10.32.1 available for this package and the
repository's `.nvmrc` Node on `PATH` or installed through mise, then run:

```sh
sh scripts/polling_guard/parser/setup.sh
```

Setup checks pnpm in this package's directory and uses its frozen lock with
lifecycle scripts disabled. The runtime does not install packages or fall back
to another checkout. Missing dependencies, parser failures and the Astro loader's
incompatible strict native version check fail visibly. Dynamic or unknown Astro
script types are reported for manual review; callers must inspect those ranges
before drawing conclusions.
Executable self-closing scripts and scripts nested inside Astro expressions also
require manual review. Astro frontmatter
and each server expression are parsed separately: bindings and references across
those fragments are not resolved as a single module and require manual review.
Explicit `.cjs` and `.cts` paths use script scope; other paths use module scope.
