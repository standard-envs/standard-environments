# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-04T10:31:36.240805+00:00`
**Knowledge Base Root:** `okf`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 178 |
| **Total Edges** | 515 |
| **Graph Density** | 0.016346 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 66 | 37.1% |
| `legacy` | 41 | 23.0% |
| `external` | 17 | 9.6% |
| `architectures` | 11 | 6.2% |
| `research` | 9 | 5.1% |
| `runbooks` | 9 | 5.1% |
| `adrs` | 8 | 4.5% |
| `root` | 7 | 3.9% |
| `schemas` | 6 | 3.4% |
| `datasets` | 4 | 2.2% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 170 | 33.0% |
| `related_to` | 142 | 27.6% |
| `references` | 69 | 13.4% |
| `implements_resource` | 46 | 8.9% |
| `supersedes` | 33 | 6.4% |
| `depends_on` | 33 | 6.4% |
| `implements` | 22 | 4.3% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 7 | 21 |
| 2 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |
| 3 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 13 | 10 | 23 |
| 4 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |
| 5 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 12 | 14 | 26 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
