# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-04T15:40:03.469357+00:00`
**Knowledge Base Root:** `okf`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 183 |
| **Total Edges** | 527 |
| **Graph Density** | 0.015823 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 70 | 38.3% |
| `legacy` | 41 | 22.4% |
| `external` | 17 | 9.3% |
| `architectures` | 12 | 6.6% |
| `research` | 9 | 4.9% |
| `runbooks` | 9 | 4.9% |
| `adrs` | 8 | 4.4% |
| `root` | 7 | 3.8% |
| `schemas` | 6 | 3.3% |
| `datasets` | 4 | 2.2% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 175 | 33.2% |
| `related_to` | 146 | 27.7% |
| `references` | 70 | 13.3% |
| `implements_resource` | 47 | 8.9% |
| `depends_on` | 34 | 6.5% |
| `supersedes` | 33 | 6.3% |
| `implements` | 22 | 4.2% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 7 | 21 |
| 2 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 13 | 14 | 27 |
| 3 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |
| 4 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 13 | 10 | 23 |
| 5 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
