# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-03T19:48:31.942064+00:00`
**Knowledge Base Root:** `okf`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 158 |
| **Total Edges** | 473 |
| **Graph Density** | 0.019068 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 59 | 37.3% |
| `legacy` | 41 | 25.9% |
| `architectures` | 10 | 6.3% |
| `research` | 9 | 5.7% |
| `runbooks` | 9 | 5.7% |
| `root` | 7 | 4.4% |
| `adrs` | 7 | 4.4% |
| `schemas` | 6 | 3.8% |
| `external` | 6 | 3.8% |
| `datasets` | 4 | 2.5% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 154 | 32.6% |
| `related_to` | 131 | 27.7% |
| `references` | 56 | 11.8% |
| `implements_resource` | 45 | 9.5% |
| `supersedes` | 33 | 7.0% |
| `depends_on` | 32 | 6.8% |
| `implements` | 22 | 4.7% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |
| 2 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 12 | 12 | 24 |
| 3 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 12 | 10 | 22 |
| 4 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 12 | 7 | 19 |
| 5 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 11 | 14 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
