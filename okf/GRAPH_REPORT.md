# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-08T19:02:58.769903+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 264 |
| **Total Edges** | 772 |
| **Graph Density** | 0.011119 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 95 | 36.0% |
| `external` | 49 | 18.6% |
| `legacy` | 43 | 16.3% |
| `agents` | 15 | 5.7% |
| `architectures` | 15 | 5.7% |
| `research` | 11 | 4.2% |
| `runbooks` | 11 | 4.2% |
| `adrs` | 8 | 3.0% |
| `root` | 7 | 2.7% |
| `schemas` | 6 | 2.3% |
| `datasets` | 4 | 1.5% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 240 | 31.1% |
| `related_to` | 197 | 25.5% |
| `references` | 180 | 23.3% |
| `implements_resource` | 52 | 6.7% |
| `depends_on` | 36 | 4.7% |
| `supersedes` | 33 | 4.3% |
| `implements` | 22 | 2.8% |
| `contains` | 12 | 1.6% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 12 | 30 |
| 2 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 3 | `okf/agents/integration.md` | `agents` | 17 | 7 | 24 |
| 4 | `okf/agents/README.md` | `agents` | 16 | 42 | 58 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
