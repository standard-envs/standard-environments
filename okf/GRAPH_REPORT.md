# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-03T22:25:23.370258+00:00`
**Knowledge Base Root:** `okf`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 162 |
| **Total Edges** | 483 |
| **Graph Density** | 0.018519 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 62 | 38.3% |
| `legacy` | 41 | 25.3% |
| `architectures` | 10 | 6.2% |
| `research` | 9 | 5.6% |
| `runbooks` | 9 | 5.6% |
| `adrs` | 8 | 4.9% |
| `root` | 7 | 4.3% |
| `schemas` | 6 | 3.7% |
| `external` | 6 | 3.7% |
| `datasets` | 4 | 2.5% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 159 | 32.9% |
| `related_to` | 133 | 27.5% |
| `references` | 57 | 11.8% |
| `implements_resource` | 46 | 9.5% |
| `supersedes` | 33 | 6.8% |
| `depends_on` | 33 | 6.8% |
| `implements` | 22 | 4.6% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 7 | 21 |
| 2 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |
| 3 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 12 | 12 | 24 |
| 4 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 12 | 10 | 22 |
| 5 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 11 | 14 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
