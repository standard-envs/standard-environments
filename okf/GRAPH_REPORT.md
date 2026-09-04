# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-04T21:29:20.103168+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 188 |
| **Total Edges** | 538 |
| **Graph Density** | 0.015303 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 73 | 38.8% |
| `legacy` | 42 | 22.3% |
| `external` | 17 | 9.0% |
| `architectures` | 13 | 6.9% |
| `research` | 9 | 4.8% |
| `runbooks` | 9 | 4.8% |
| `adrs` | 8 | 4.3% |
| `root` | 7 | 3.7% |
| `schemas` | 6 | 3.2% |
| `datasets` | 4 | 2.1% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 179 | 33.3% |
| `related_to` | 150 | 27.9% |
| `references` | 71 | 13.2% |
| `implements_resource` | 48 | 8.9% |
| `depends_on` | 35 | 6.5% |
| `supersedes` | 33 | 6.1% |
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
