# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-02T14:44:01.766007+00:00`
**Knowledge Base Root:** `okf`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 119 |
| **Total Edges** | 348 |
| **Graph Density** | 0.024783 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `legacy` | 40 | 33.6% |
| `codebase` | 32 | 26.9% |
| `architectures` | 8 | 6.7% |
| `root` | 7 | 5.9% |
| `research` | 6 | 5.0% |
| `schemas` | 6 | 5.0% |
| `external` | 6 | 5.0% |
| `adrs` | 5 | 4.2% |
| `runbooks` | 5 | 4.2% |
| `datasets` | 4 | 3.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 105 | 30.2% |
| `related_to` | 89 | 25.6% |
| `references` | 46 | 13.2% |
| `implements_resource` | 34 | 9.8% |
| `supersedes` | 33 | 9.5% |
| `depends_on` | 23 | 6.6% |
| `implements` | 18 | 5.2% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |
| 2 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 12 | 12 | 24 |
| 3 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 10 | 11 | 21 |
| 4 | `okf/architectures/content-addressed-storage.md` | `architectures` | 10 | 10 | 20 |
| 5 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 10 | 9 | 19 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
