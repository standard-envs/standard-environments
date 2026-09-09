# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T21:25:57.346558+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 409 |
| **Total Edges** | 1032 |
| **Graph Density** | 0.006184 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 142 | 34.7% |
| `research` | 70 | 17.1% |
| `external` | 64 | 15.6% |
| `legacy` | 60 | 14.7% |
| `architectures` | 19 | 4.6% |
| `agents` | 15 | 3.7% |
| `runbooks` | 13 | 3.2% |
| `adrs` | 9 | 2.2% |
| `root` | 7 | 1.7% |
| `schemas` | 6 | 1.5% |
| `datasets` | 4 | 1.0% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 343 | 33.2% |
| `references` | 297 | 28.8% |
| `related_to` | 221 | 21.4% |
| `implements_resource` | 55 | 5.3% |
| `depends_on` | 39 | 3.8% |
| `supersedes` | 33 | 3.2% |
| `contains` | 22 | 2.1% |
| `implements` | 22 | 2.1% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/agents/integration.md` | `agents` | 22 | 16 | 38 |
| 2 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 15 | 33 |
| 3 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 14 | 32 |
| 4 | `okf/agents/README.md` | `agents` | 16 | 52 | 68 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 10 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
