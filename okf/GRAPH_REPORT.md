# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-05T21:06:11.846355+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 199 |
| **Total Edges** | 591 |
| **Graph Density** | 0.014999 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 78 | 39.2% |
| `legacy` | 42 | 21.1% |
| `external` | 17 | 8.5% |
| `architectures` | 15 | 7.5% |
| `research` | 11 | 5.5% |
| `runbooks` | 11 | 5.5% |
| `adrs` | 8 | 4.0% |
| `root` | 7 | 3.5% |
| `schemas` | 6 | 3.0% |
| `datasets` | 4 | 2.0% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 185 | 31.3% |
| `related_to` | 155 | 26.2% |
| `references` | 108 | 18.3% |
| `implements_resource` | 52 | 8.8% |
| `depends_on` | 36 | 6.1% |
| `supersedes` | 33 | 5.6% |
| `implements` | 22 | 3.7% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 16 | 14 | 30 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |
| 4 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 13 | 11 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
