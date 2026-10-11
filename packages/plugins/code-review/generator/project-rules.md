# Project Rules
These are the project's engineering rules. Every change is expected to follow them, and a review may cite a rule by its number.

## Code

**R-01.** New code must match the surrounding code's naming, idiom, and comment density.

**R-02.** Every function, method, and class must have a docstring. No comment or docstring body may run over two lines, except a note of up to four lines that explains why code which looks wrong is correct.

**R-03.** A fact is stated once. A new case is added as a row in the existing registry, not as another special case in code.

**R-04.** If supporting the next provider, CLI, or grader would need a code edit, the code must derive it from data the system already carries.

**R-05.** Defaults must be the narrowest, backwards-compatible value.

**R-06.** Harbor owns execution and grading. Project code covers the marketplace, calibration, catalog, and authoring, and must not reimplement what Harbor does.

**R-07.** Python code must be formatted with `ruff format` and pass ruff and mypy. TypeScript code must pass `tsc` and eslint.

## Tests

**R-08.** Every bug fix must come with a test that fails before the fix and passes after it.

**R-09.** Test fixtures must match the shape that production code actually writes.

**R-10.** A test assertion must not be weakened to make a test pass.

**R-11.** Tests that need a database must use a dedicated test database whose name starts with `ge_test`, set through `GE_API_TEST_DATABASE_URL`, never the application database.

## Dependencies and migrations

**R-12.** Every dependency must be pinned with `==`.

**R-13.** Every new or updated package must be at least 14 days old when resolved.

**R-14.** The Alembic migration history must have exactly one head.

## Database and configuration

**R-15.** The application database is Cloud SQL, named by `GE_API_DATABASE_URL` in the root `.env`. There is no default value.

**R-16.** The local Postgres on port 5432 is for `ge_test*` databases only.

**R-17.** Everything the app needs to start must live in the repository. Settings come from `.env`, and no setting may name a path under `/tmp`. Connections are made inside the app, and Cloud SQL is reached through `GE_API_CLOUD_SQL_INSTANCE`, never through a separate proxy process. Code must not write under `/tmp` or `~/.cache`.
