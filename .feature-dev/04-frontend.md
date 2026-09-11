# Frontend implementation

## Implemented

- Settings now fetches credential options from the server-authored
  `/settings/credential-options` registry endpoint.
- Added the CheaperInference `CI` descriptor with API-key-only input and a
  provider-specific paste hint while retaining the unknown-provider fallback.
- Parsed additive agent `model_routes` and kept Platform and user-funded model
  rows distinct by funding route and credential identity.
- Propagated `gateway: "litellm"`, the selected credential ID, and
  `byo_api_key` source through the full and compact run builders.
- Multi-harness compatibility requires one common provider model, funding route,
  and credential.
- Internal deployment aliases are not part of the frontend contract or UI.

## Verification

- Independent `pnpm type-check`: passed.
- Independent `pnpm lint`: passed.
- Independent full `pnpm test -- --run`: 83 files and 1,404 tests passed.
- Agent verification also completed a production build successfully.
- `git diff --check` passed.

## Remaining delivery proof

- Browser acceptance against the live API and paid two-user execution/cleanup
  evidence remain after Checkpoint 2.
