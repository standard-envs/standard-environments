# Ramp-up guide: general-environments

A Nextra (Next.js) site that takes a new Python/TypeScript engineer through the whole system: mental model, getting it running, a five-area tour (API request path, job lifecycle, results ingest, web data layer, contribution loop), glossary, a reading order with exercises and a self-check quiz.

## View it

From `ramp-up/` at the repo root:

```sh
bun install --frozen-lockfile --ignore-scripts
bun run build
bun run start   # http://localhost:3000
```

or `bun run dev` for live editing.

## Known gaps

The Python backend (API, worker, CLI) never ran when this was built because the private `harbor` fork was unreadable; those parts are read from code or replayed. Each page labels its evidence (RAN / REPLAY / MOCK / READ). See the "Known gaps" callout on the home page.
