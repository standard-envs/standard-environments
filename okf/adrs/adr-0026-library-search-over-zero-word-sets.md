---
type: adr
title: "ADR-0026: The Library Has One Keyword Search, Read Over Zero From Stored Per-Benchmark Word Sets"
description: "The Benchmark Library's keyword search of at most 20 words reads over Zero, with no REST call, from word sets the catalog-index build stores per current benchmark, holding its name, organization, description and every member task's names, text and metadata (MCP server names included); a benchmark matches when each word is somewhere in it."
tags:
  - adr
  - search
  - zero
  - catalog
  - performance
timestamp: "2026-12-09"
status: stable
related:
  - "okf/architectures/catalog-search-index.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
depends_on:
  - "okf/architectures/catalog-search-index.md"
links:
  - "https://linear.app/standard-environments/issue/STA-469"
  - "https://linear.app/standard-environments/issue/STA-889"
  - "https://linear.app/standard-environments/issue/STA-938"
---

# ADR-0026: The Library Has One Keyword Search, Read Over Zero From Stored Per-Benchmark Word Sets

## Status

[ADR-0119](adr-0119-ranked-dual-tantivy-search.md) partially supersedes this
decision for keyword queries, advanced filters and granular Task Search.
The planned change keeps live Library browsing on Zero. The word sets and
routing rules below describe the original search and remain in use until cutover.

Accepted on 2026-12-09 on [STA-469](https://linear.app/standard-environments/issue/STA-469). The
principal's two rulings that day are the agreement, quoted as written:

> 262 did the opposite then it removed the zero search 262 was the make the checkbox on search the
> only option and over zero by creating an elasitc search type index on the zero read

> yeah we want to be able to pull all the metadata, mcp names etc so its useful liek elastic search
> and fast

Matching per benchmark (decision 3) was settled on 2026-12-09 by research ticket R-469U, under the
principal's ruling that day that the run settles such design questions by research. It accepts two
trade-offs: a two-word query can match a benchmark whose two words are in different tasks, and a plain
keyword search drops the "N matching tasks" line from the cards.

## Date

2026-12-09

## Context

Every keyword on `/benchmarks` went to REST as `search_tasks` and read the Tantivy index, whose page
scope (`BENCHMARKS_PAGE`) holds no generated metadata, so an MCP server name found nothing. A trial
that matched each task's text with `ILIKE` inside zero-cache took 3.4–6.5 s a search (#3305).

## Decision

1. **One stored word set per current benchmark.** The catalog-index build writes, from its snapshot,
   the unique lowercased whitespace tokens of each current publication and its `benchmark` members
   into `benchmark_search_chunks`, rewriting only sets whose digest changed. Ordinary tokens pack
   into rows of at most 256 bytes. Oversized tokens use 200-code-point windows with 99-code-point
   overlap and at most 800 UTF-8 text bytes per row. Every Library term of at most 100 code points
   fits wholly in a window wherever it occurs in the source token.
2. **Read over Zero.** Zero publishes the chunks, and the page runs `datasets.searchWord` once per
   word: the current publications with a chunk containing that word. Direct longer terms are still
   accepted and match when a single stored chunk contains them.
3. **Per-benchmark matching.** A benchmark matches when each word is in its name, organization or
   description, or in one of its chunks; the words may come from different tasks. `GET /datasets?q=`
   applies the same rule. The builder's `search_tasks` keeps Tantivy.
4. **The page sends no `search_tasks`.** A link that carries it searches the same way; the flag stays
   for the builder and API callers.
5. **Use Python 3.13 and Unicode 15.1 for word matching.** On 2026-12-16
   [STA-938](https://linear.app/standard-environments/issue/STA-938) adopted
   `catalog_search.search_tokens` and `split_words` as the definition for stored words, live
   metadata and queries. Lowercase the whole input before splitting. Generate the TypeScript
   rule and SQL migration data together as described in the
   [catalog search index](../architectures/catalog-search-index.md#generated-word-rule).
   Coordinate Unicode upgrades with the readers, writers and index rebuild.
   `GET /datasets` reads live metadata from `datasets.search_text`, a generated column holding
   `search_lower_v1(name || ' ' || org || ' ' || coalesce(description, ''))`. Migration
   `8e0d251960a9` freezes that SQL function from the generated tables. Each word must appear
   there, or in a word set, as a literal case-sensitive substring. A query with no words adds
   no keyword filter and starts no task search. Zero does not publish the column.
   The Library page lowers that same string with the generated `pinnedLower` and splits the
   query with the generated `splitSearchWords`. `datasets.searchWord` lowers its argument the
   same way (STA-938-B).
   A canonical benchmark's Tasks page matches a member's name and title the same way through
   `search_lower_v1`, which a row trigger stores in the member row (STA-938-C). The trigger
   replaces RES-938's plan to rewrite both writer functions: it covers every write path and
   waits out writers compiled before it, so none stores the old `lower` afterwards.
   For non-benchmark tasks, `GET /tasks` matches each piece against `tasks.search_text`
   (STA-938-D). A row trigger stores the same pinned name and title for every visibility,
   so visibility changes need no refresh. Keeping the text on the task gives the planner
   column statistics and preserves the single-table page scan. Computing it during search
   made counts [14 to 17 times slower](../architectures/catalog-search-index.md#generated-word-rule).

Node 24.22.1 maps U+A7CE to U+A7CF. Python 3.13 keeps them distinct. With the decimal words
0 through 18 and both characters, that gives 20 query pieces in Node and 21 in Python.
The difference can change which publications match and which reader runs.

The Library keeps the REST route above 20 pieces, because long searches were slower over Zero,
which opens one view per word. On 2026-12-13, on 370 synthetic publications and 89,674 chunks,
the median time to cards and enabled facets was 1,504 ms on Zero and 684 ms on REST for 21 words,
and 2,449 ms and 781 ms for 40. Decided on 2026-12-16 on
[STA-889](https://linear.app/standard-environments/issue/STA-889): reopen only with a Zero route
measured no slower than REST on the same searches.

## Alternatives considered

- **Per-task `ILIKE` in zero-cache** (#3305): 3.4–6.5 s a search, and 340.6 MB more replica.
- **One row per word** in zero-cache's SQLite: 86–497 ms a word over 10–60 MB of word sets, against
  12–58 ms for 256-byte chunks (measured 2026-12-09, `publication_search.CHUNK_BYTES`).
- **One row per benchmark holding its whole set**: 7–32 ms, but a common word syncs 9.7–58 MB to the
  browser, against at most 216 KB for chunks.
- **Per-task matching**, where every word must be in one task: needs a word set per task, many times
  larger; left for the principal to choose.

## Consequences

- A keyword search lists benchmarks and shows no count of matching tasks.
- A search sees an edit after the next index build that edit starts.
- Each build logs how many bytes of word sets it holds (`search word sets: N benchmarks, B bytes`).

### Task list read and write costs

On 2026-12-16, PostgreSQL 18.7 searched 350,010 synthetic tasks (350,003 non-benchmark,
10,502 titles containing Σ). The first 25 paired updates took 0.900 ms on main and
1.033 ms with the column (+14.78%) at one-minute loads of 1.68 to 2.49. The repeat
started at 1.40 and ended at 2.22. It kept all 25 warm interleaved pairs per statement,
including updates at load 2.215. Median SQL execution times in ms on that repeat
compare `2f036f514` with `c7caadbad`. Counts and ordered first pages matched.

| Viewer and query | Main count | Stored count | Main page | Stored page |
|---|---:|---:|---:|---:|
| Contributor, `parser` | 383.223 | 87.486 | 2.915 | 0.743 |
| Contributor, `fix parser module` | 490.819 | 95.119 | 38.041 | 8.019 |
| Admin, `parser` | 135.275 | 44.911 | 0.579 | 0.160 |
| Admin, `fix parser module` | 175.618 | 47.500 | 7.492 | 1.563 |

A one-row `SET summary = summary` took 0.868 ms on main and 0.887 ms with the column
(+2.19%). The search trigger recorded zero calls. Median WAL grew from 2,194 to
2,251 bytes and that row grew from 240 to 297 bytes. The task heap occupied
89,096,192 bytes on main and 200,163,328 bytes after backfill. Plain `VACUUM` left
both sizes unchanged. `pgstattuple` then found zero dead tuples in either heap and
1,902,888 versus 90,186,476 bytes of reusable free space.
