# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-05T01:58:35.514857+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 190 |
| **Total Edges** | 547 |
| **Graph Density** | 0.015233 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 75 | 39.5% |
| `legacy` | 41 | 21.6% |
| `external` | 17 | 8.9% |
| `architectures` | 13 | 6.8% |
| `runbooks` | 10 | 5.3% |
| `research` | 9 | 4.7% |
| `adrs` | 8 | 4.2% |
| `root` | 7 | 3.7% |
| `schemas` | 6 | 3.2% |
| `datasets` | 4 | 2.1% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 182 | 33.3% |
| `related_to` | 153 | 28.0% |
| `references` | 72 | 13.2% |
| `implements_resource` | 49 | 9.0% |
| `depends_on` | 36 | 6.6% |
| `supersedes` | 33 | 6.0% |
| `implements` | 22 | 4.0% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 14 | 14 | 28 |
| 2 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 7 | 21 |
| 3 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |
| 4 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 13 | 9 | 22 |
| 5 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 13 | 5 | 18 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
