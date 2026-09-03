# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-03T01:53:28.365711+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 145 |
| **Total Edges** | 428 |
| **Graph Density** | 0.020498 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 51 | 35.2% |
| `legacy` | 40 | 27.6% |
| `architectures` | 9 | 6.2% |
| `research` | 9 | 6.2% |
| `root` | 7 | 4.8% |
| `runbooks` | 7 | 4.8% |
| `adrs` | 6 | 4.1% |
| `schemas` | 6 | 4.1% |
| `external` | 6 | 4.1% |
| `datasets` | 4 | 2.8% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 133 | 31.1% |
| `related_to` | 120 | 28.0% |
| `references` | 52 | 12.1% |
| `implements_resource` | 41 | 9.6% |
| `supersedes` | 33 | 7.7% |
| `depends_on` | 28 | 6.5% |
| `implements` | 21 | 4.9% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |
| 2 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 12 | 12 | 24 |
| 3 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 12 | 10 | 22 |
| 4 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 10 | 11 | 21 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 10 | 10 | 20 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
