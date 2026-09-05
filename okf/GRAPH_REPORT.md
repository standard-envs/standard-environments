# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-05T04:12:20.362346+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 193 |
| **Total Edges** | 553 |
| **Graph Density** | 0.014923 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 76 | 39.4% |
| `legacy` | 42 | 21.8% |
| `external` | 17 | 8.8% |
| `architectures` | 13 | 6.7% |
| `runbooks` | 11 | 5.7% |
| `research` | 9 | 4.7% |
| `adrs` | 8 | 4.1% |
| `root` | 7 | 3.6% |
| `schemas` | 6 | 3.1% |
| `datasets` | 4 | 2.1% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 185 | 33.5% |
| `related_to` | 155 | 28.0% |
| `references` | 72 | 13.0% |
| `implements_resource` | 50 | 9.0% |
| `depends_on` | 36 | 6.5% |
| `supersedes` | 33 | 6.0% |
| `implements` | 22 | 4.0% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 15 | 14 | 29 |
| 2 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 7 | 21 |
| 3 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |
| 4 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 13 | 9 | 22 |
| 5 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
