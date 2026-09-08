# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-08T16:37:02.264800+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 207 |
| **Total Edges** | 607 |
| **Graph Density** | 0.014235 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 84 | 40.6% |
| `legacy` | 43 | 20.8% |
| `external` | 18 | 8.7% |
| `architectures` | 15 | 7.2% |
| `research` | 11 | 5.3% |
| `runbooks` | 11 | 5.3% |
| `adrs` | 8 | 3.9% |
| `root` | 7 | 3.4% |
| `schemas` | 6 | 2.9% |
| `datasets` | 4 | 1.9% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 198 | 32.6% |
| `related_to` | 155 | 25.5% |
| `references` | 111 | 18.3% |
| `implements_resource` | 52 | 8.6% |
| `depends_on` | 36 | 5.9% |
| `supersedes` | 33 | 5.4% |
| `implements` | 22 | 3.6% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |
| 4 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 13 | 11 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
