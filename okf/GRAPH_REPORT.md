# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-02T18:39:16.721780+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 125 |
| **Total Edges** | 386 |
| **Graph Density** | 0.024903 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `legacy` | 40 | 32.0% |
| `codebase` | 38 | 30.4% |
| `architectures` | 8 | 6.4% |
| `research` | 8 | 6.4% |
| `root` | 7 | 5.6% |
| `runbooks` | 7 | 5.6% |
| `adrs` | 6 | 4.8% |
| `schemas` | 6 | 4.8% |
| `datasets` | 4 | 3.2% |
| `external` | 1 | 0.8% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `related_to` | 112 | 29.0% |
| `sources_from` | 110 | 28.5% |
| `references` | 47 | 12.2% |
| `implements_resource` | 39 | 10.1% |
| `supersedes` | 33 | 8.5% |
| `depends_on` | 25 | 6.5% |
| `implements` | 20 | 5.2% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 11 | 10 | 21 |
| 2 | `okf/adrs/adr-0001-conversion-import-boundary.md` | `adrs` | 11 | 5 | 16 |
| 3 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 10 | 12 | 22 |
| 4 | `okf/schemas/task-toml.md` | `schemas` | 10 | 8 | 18 |
| 5 | `okf/architectures/self-hosted-model-relay.md` | `architectures` | 9 | 18 | 27 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
