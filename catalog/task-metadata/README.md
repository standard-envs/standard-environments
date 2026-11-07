# Task metadata records

Generated catalog metadata for every published task, one gzipped JSON Lines file per
benchmark folder (`<benchmark>.jsonl.gz`). Each line is one task's record as the
[task-metadata plugin](https://github.com/davidbzyk/task-metadata) writes it:

- `dataset`, `task` and `instruction_sha256`, the hash of the instruction it describes;
- facts read from the task folder by script: `mcp`, `environment`, `shape`, `grading`, `declared`;
- `judgment`, written by a model: `summary`, `keywords`, `deliverable`, `software`, `skills`,
  `instruction_language`;
- `generator`: the plugin version, model and prompt hash that wrote it.

Files are written by `task-metadata export`, which sorts records and stores no timestamp,
so an unchanged benchmark re-exports byte for byte. They are loaded into
`task_metadata_documents` with `ge-ingest task-metadata-import`: decompress a file and pass
it as `--input`, dry run first (`okf/architectures/task-metadata-documents.md`).
