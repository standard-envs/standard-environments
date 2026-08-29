# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-08-29T18:39:07.562520+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 100 |
| **Total Edges** | 310 |
| **Graph Density** | 0.031313 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `legacy` | 42 | 42.0% |
| `codebase` | 18 | 18.0% |
| `root` | 7 | 7.0% |
| `architectures` | 7 | 7.0% |
| `research` | 6 | 6.0% |
| `schemas` | 6 | 6.0% |
| `adrs` | 5 | 5.0% |
| `runbooks` | 5 | 5.0% |
| `datasets` | 4 | 4.0% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 82 | 26.5% |
| `related_to` | 82 | 26.5% |
| `references` | 41 | 13.2% |
| `implements_resource` | 34 | 11.0% |
| `supersedes` | 34 | 11.0% |
| `depends_on` | 20 | 6.5% |
| `implements` | 17 | 5.5% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 11 | 5 | 16 |
| 2 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 10 | 12 | 22 |
| 3 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 10 | 9 | 19 |
| 4 | `okf/schemas/task-toml.md` | `schemas` | 10 | 8 | 18 |
| 5 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 8 | 11 | 19 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
