# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-04T17:16:14.008297+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 165 |
| **Total Edges** | 465 |
| **Graph Density** | 0.017184 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 58 | 35.2% |
| `legacy` | 40 | 24.2% |
| `external` | 17 | 10.3% |
| `architectures` | 10 | 6.1% |
| `research` | 9 | 5.5% |
| `runbooks` | 8 | 4.8% |
| `root` | 7 | 4.2% |
| `adrs` | 6 | 3.6% |
| `schemas` | 6 | 3.6% |
| `datasets` | 4 | 2.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 147 | 31.6% |
| `related_to` | 129 | 27.7% |
| `references` | 65 | 14.0% |
| `implements_resource` | 42 | 9.0% |
| `supersedes` | 33 | 7.1% |
| `depends_on` | 28 | 6.0% |
| `implements` | 21 | 4.5% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 13 | 10 | 23 |
| 3 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |
| 4 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 11 | 14 | 25 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 11 | 10 | 21 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
