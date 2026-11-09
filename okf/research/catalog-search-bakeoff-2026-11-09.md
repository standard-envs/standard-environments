---
type: research
title: "Catalog search bake-off"
description: "Four exact-search and five vector designs measured on the real 169,620-task public catalog after one word stalled a builder chat for ten minutes; Tantivy won."
tags: [search, performance, benchmark-builder, catalog, evidence]
status: draft
sources:
  - id: benchmark-builder
    resource: "okf/architectures/benchmark-builder.md"
  - id: task-metadata-documents
    resource: "okf/architectures/task-metadata-documents.md"
  - id: dataset-filters
    resource: "services/api/src/ge_api/services/dataset_filters.py"
  - id: cs276-inverted-index
    resource: "https://web.stanford.edu/class/cs276/19handouts/lecture2-intro-boolean-1per.pdf"
  - id: cs276-wildcards
    resource: "https://web.stanford.edu/class/cs276/handouts/lecture3-tolerant-retrieval-handout-1-per.pdf"
  - id: cs276-efficient-scoring
    resource: "https://web.stanford.edu/class/cs276/19handouts/lecture10-efficient-scoring-1per.pdf"
  - id: russ-cox-trigram-index
    resource: "https://swtch.com/~rsc/regexp/regexp4.html"
  - id: github-blackbird
    resource: "https://github.blog/engineering/architecture-optimization/the-technology-behind-githubs-new-code-search/"
  - id: elastic-wildcard
    resource: "https://www.elastic.co/blog/find-strings-within-strings-faster-with-the-new-elasticsearch-wildcard-field"
  - id: postgres-gin
    resource: "https://www.postgresql.org/docs/current/gin.html"
  - id: pg-trgm
    resource: "https://www.postgresql.org/docs/current/pgtrgm.html"
generated:
  by: "claude/catalog-search-bakeoff"
  at: "2026-11-09T21:15:00Z"
---

# Catalog search bake-off

Tantivy won. On the real public catalog, excluding full-sentence queries, its slowest search took 142 ms one at a time and 1.44 s with 200 searches running at once, and it did no database work. Sentences reached 986 ms one at a time. No production code changed in this work, and the build is planned separately.

## Why this was measured

A benchmark-builder chat on 2026-11-09 took 769.6 s. One `search_benchmarks` call for "biology" took 620.9 s of it, startup took 78.1 s, and about 71 s went to model steps and 16 tool calls.

The cost comes from how the statement is written, so it applies to any term:

- `matching_members` in `services/api/src/ge_api/services/dataset_filters.py` puts `Task.task_id.in_(metadata_text_set(q))` under an `OR`, and Postgres ran that subquery once per task, about 172,765 times.
- The `OR` spans two tables, which makes it a join filter that neither table's index can serve.
- Six task columns are matched with unindexed `ILIKE`.
- One term reached three text sources across two statements in `services/api/src/ge_api/services/dataset_reads.py`.
- `Broker.post` in `packages/ge-core/src/ge_core/plugin_session.py` treats its 120 s request timeout as the API being away and retries until the runtime's idle time runs out. This call was sent five times, and the database kept working after each caller left. The five orphaned queries ran 32 to 40 minutes before they were cancelled.

The principal required a design that works for any term, looks each term up once, and adds no database load.

## Method

- **Data.** One read-only production export, 18.7 s: 169,620 public tasks, 169,615 with generated metadata, and 287 benchmarks. Each task's text is its searchable columns plus its generated `search_text` lines. Benchmark names, organizations and descriptions, and taxonomy assignment labels, which today's search also matches, were left out. The vocabulary is 515,617 tokens.
- **Queries.** One fixed set of 969 from the real vocabulary, drawn with a fixed seed and run once per measurement: 600 single words (100 from each of six frequency bands), 100 substrings, 100 two-word, 50 three-word, 30 with punctuation (`c++`, `node.js`, `.net`), 30 with no match, 28 taxonomy labels, 20 short (`ai`, `go`, `r`) and 11 full-sentence asks from the builder eval cases.
- **Answer key.** A full scan where every query word must appear as a case-insensitive substring. Today's search matches the whole query as one phrase within a field, so all-words matching is a planned change and these totals do not show unchanged results for multi-word queries. The key covers the 958 queries that are not sentences.
- **What a search returned.** The matching set, per-benchmark counts and a fair-sample first page of 100. File candidates did the counting outside the index, and their times include it.
- **Machine.** Apple M5 Max, 18 cores, 128 GB. Local Postgres 18.6 with 128 MB `shared_buffers`, shared with other sessions. Production is Postgres 18.4 with about 4.3 GB. Cache state was not controlled: no cache was cleared or deliberately warmed, and candidates ran in one order after the index builds. Page counts are `EXPLAIN (ANALYZE, BUFFERS)` hits plus reads, which count pages touched whatever the buffer size. Hits and reads were not recorded separately.
- **Not judged.** Index build time, because the index is rebuilt only when the catalog changes.

## Exact search

One pass over all 969 queries, one at a time, in milliseconds. "Correct" is out of 958.

| Candidate | p50 | p99 | Worst | Correct | Database pages p50 / p99 / worst | On disk |
|---|---|---|---|---|---|---|
| Trigram in Postgres | 7.0 | 1,271 | 1,393 | 958 | 1,311 / 60,804 / 99,874 | 133 MB index |
| Ripgrep over flat text | 25.5 | 1,050 | 3,157 | 958 | none | 181 MB text |
| Tantivy | 50.0 | 255 | 986 | 937 | none | 30.5 MB index |
| Stanford word index in Postgres | 10.6 | 23,861 | 60,512 | 933 | 1,680 / 76,372 / 1,021,100 | 86 MB + 28 MB indexes |

The three finalists under pressure, 958 queries each run once, sentences excluded, in milliseconds. No measure had an error. Ripgrep and trigram were not run at 200 because they had already lost at 50.

| Measure | p50 | p99 | Worst | Searches per second |
|---|---|---|---|---|
| Tantivy, one at a time | 47.3 | 141 | 142 | 17 |
| Ripgrep, 2 cores, one at a time | 26.6 | 707 | 1,043 | 12 |
| Trigram, no parallel workers, one at a time | 6.0 | 1,287 | 1,328 | 16 |
| Tantivy, 50 at once | 178 | 548 | 703 | 223 |
| Ripgrep, 50 at once, all cores | 262 | 9,447 | 15,475 | 52 |
| Trigram, 50 at once | 134 | 16,696 | 19,768 | 44 |
| Tantivy, 200 at once | 316 | 1,140 | 1,437 | 215 |

### Tantivy: worked

Tantivy keeps a dictionary of every word and a list of tasks per word. A query runs its substring pattern over the dictionary and merges the lists of the words that match, which is the wildcard design in Stanford's CS276 lecture. The worst single-word search took 97 ms. Throughput stayed at 215 to 223 searches per second from 50 to 200 at once, so the extra searches waited and none failed.

All 21 wrong answers are tokenizer gaps: 20 taxonomy labels holding a bare `&`, and `.net` (102 of 156 found). The tokenizer drops `&` and the leading dot, so those query words match no dictionary entry. Shipping requires 958 of 958.

Full sentences took a median of 519 ms and a worst of 986 ms, because each word runs its own pattern, and they found nothing because every word must match.

### Ripgrep: correct, did not hold under load

Ripgrep has no index and reads all 181 MB on each search, and its answers match the key almost by construction. The worst single word took 265 ms. One process per word made sentence asks its worst case at 3,157 ms. With 50 searches at once its worst reached 15.5 s.

### Trigram in Postgres: correct, too much database work

This is the smallest change to existing code and it got every answer right. A common term touched up to 99,874 buffer pages in one search, about 800 MB of 8 KB page accesses counting cached and uncached alike, and 50 searches at once reached a worst of 19.8 s. The slowest single search was `go`, at 1,393 ms, a term too short to yield trigrams. The test pinned `enable_seqscan = off`, so trigram with the planner left alone is unmeasured.

### Stanford word index in Postgres: failed

A trigram index over the vocabulary expanded each term to its matching words, and a GIN index on each task's `text[]` of words found the tasks. It was recommended before any test ran, and it came last.

Left alone, the planner chose a sequential scan. `upload` (128 words) took 9,345 ms and 50,268 pages, against 13 ms and 1,029 pages with sequential scans off. `abe` (779 words) took 26,151 ms against 86 ms. With the planner pinned, broad expansions still failed: `on`, `or`, `c`, `r` and two sentences hit the 60 s limit. Its 25 wrong answers are the same 21 tokenizer gaps plus those four single-term timeouts.

## Vector search

Vector candidates return the 100 nearest tasks by meaning. Times are in milliseconds and exclude embedding the query, which took about 6 ms for the dense model on this Mac's GPU.

| Candidate | What it is | p50 | p99 | Worst | Word recall | Overlap with exact | Sentence asks | On disk |
|---|---|---|---|---|---|---|---|---|
| HNSW | Graph over dense vectors | 0.35 | 0.55 | 0.90 | 41% | 67% | 49% | 546 MB |
| IVF-PQ | Clustered, compressed dense vectors | 0.24 | 0.28 | 1.62 | 37% | 46% | 50% | 19 MB |
| Learned sparse | Model-weighted words through inverted lists | 1.23 | 2.27 | 7.60 | 64% | 22% | 51% | 179 MB |
| Hybrid | Tantivy BM25 and HNSW merged by reciprocal rank | 0.51 | 2.12 | 5.65 | 84% | 55% | 65% | HNSW plus Tantivy |
| Exact dense | Every vector compared, the reference | 4.58 | 5.61 | 11.39 | 49% | reference | 49% | 521 MB |

- **Word recall** is how many tasks that literally hold a single-word query reached the top 100, out of at most 100.
- **Overlap with exact** is the share of a candidate's top 100 that exact dense search also returned.
- **Sentence asks** is the share of the top 100 meeting a builder eval case's constraints. Only 2 of the 11 asks have checkable constraints, so this column is directional. On the procurement ask hybrid scored 0.49 and the others 0 to 0.07; on the Excel ask every candidate scored 0.8 to 1.0.
- Label precision was computed and left out, because taxonomy label text also appears in task columns and so does not measure independently.

Settings, untuned: dense model `BAAI/bge-base-en-v1.5` (768 dimensions, normalized) over up to 1,500 characters of summary, deliverable, keywords, skills and software; sparse model `opensearch-project/opensearch-neural-sparse-encoding-v2-distill`; HNSW M 16, efConstruction 64, efSearch 200; `IVF2048,PQ64x8` with nprobe 64.

What this showed:

- Vectors cannot replace exact search. They return a ranked top 100, so they give neither the full match set nor the per-benchmark counts the benchmarks page and builder use.
- Dense vectors are weakest on literal words. Exact dense search found 49% of the tasks holding a word, and software names and product terms are searched as literal words.
- Meaning search covers what exact search cannot. Every exact candidate found nothing for full-sentence asks, because every word must match.
- Hybrid is the design to start from if sentence search is built. It had the best word recall and the best sentence result, at a p50 of 0.51 ms before embedding.
- `pgvector` was not tested. The local role `ge` cannot `create extension vector` and no superuser was used, so HNSW ran in FAISS and has no Postgres page counts. Production has `vector` 0.8.5 available and not installed.

## Decision

- Exact catalog search moves to a Tantivy index over the public catalog, each term looked up once, with per-benchmark counts rolled up from that one result.
- The index file lives in GCS and each API container keeps a read-only copy, swapped after every change to the indexed text, including a metadata-only import. This is an exception to the standing rules against state on the host and files held in memory. The principal accepted it on 2026-11-09 because the index is 31 MB and is rebuilt from the catalog.
- Vector or hybrid search for full-sentence asks is later work.

## Not measured

- Production hardware, or a Rust index called from the API process. These runs used Python threads in one process.
- Controlled cold or warm cache state. Results may reflect run order on a machine with 128 GB of memory.
- A person's private tasks and the taxonomy filters, which are not in the test index.
- Benchmark name, organization and description matching, and taxonomy assignment labels, which today's search ORs with task text.
- Parity with today's whole-phrase results on multi-word queries.
- Trigram with the planner left alone, and `pg_bigm`, which is available in production.
- Query embedding on CPU.
- Vector settings other than those above.

## Lessons for the next measurement

- Reasoning is not evidence. The design recommended first, Stanford in Postgres, came last once it ran.
- Run each query once per measurement, from a fixed set across frequency bands. Repeating a word across rounds measures the cache.
- Stop the timer before any answer check. The first Postgres timer included the check's `SELECT`.
- Record pages as well as milliseconds. Trigram had a 7 ms median and a 99,874-page worst case.
- Test the finalists under concurrency. One at a time, trigram's p50 of 6.0 ms beat Tantivy's 47.3 ms, and at 50 at once its worst was 28 times Tantivy's.

## Reproducing

The scripts and result files are in the principal's notes repo at `.notes/scratch/2026-11-09-search-bakeoff/`: `export_catalog.py`, `build_corpus.py`, `make_queries.py`, `truth.py`, `load_pg.py`, `build_files.py`, `run_lexical.py`, `embed.py`, `embed_queries.py`, `load_vectors.py`, `run_vector.py`, `report.py`, `finalists.py` and `tantivy_200.py`, with `results.json`, `finalists.json` and `tantivy_200.json`. They ran on Python 3.12 with tantivy 0.27.0, faiss 1.15.1, torch 2.14.1 and sentence-transformers 6.2.0. Built indexes and embeddings stayed in a throwaway local cache.
