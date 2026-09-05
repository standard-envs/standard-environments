# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-05T02:38:42.285922+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 186 |
| **Total Edges** | 533 |
| **Graph Density** | 0.015490 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 71 | 38.2% |
| `legacy` | 42 | 22.6% |
| `external` | 17 | 9.1% |
| `architectures` | 12 | 6.5% |
| `runbooks` | 10 | 5.4% |
| `research` | 9 | 4.8% |
| `adrs` | 8 | 4.3% |
| `root` | 7 | 3.8% |
| `schemas` | 6 | 3.2% |
| `datasets` | 4 | 2.2% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 178 | 33.4% |
| `related_to` | 148 | 27.8% |
| `references` | 70 | 13.1% |
| `implements_resource` | 48 | 9.0% |
| `depends_on` | 34 | 6.4% |
| `supersedes` | 33 | 6.2% |
| `implements` | 22 | 4.1% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 14 | 14 | 28 |
| 2 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 7 | 21 |
| 3 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |
| 4 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 13 | 10 | 23 |
| 5 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
