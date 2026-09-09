# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T18:05:23.628123+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 290 |
| **Total Edges** | 832 |
| **Graph Density** | 0.009927 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 107 | 36.9% |
| `legacy` | 57 | 19.7% |
| `external` | 49 | 16.9% |
| `agents` | 15 | 5.2% |
| `architectures` | 15 | 5.2% |
| `research` | 11 | 3.8% |
| `runbooks` | 11 | 3.8% |
| `adrs` | 8 | 2.8% |
| `root` | 7 | 2.4% |
| `schemas` | 6 | 2.1% |
| `datasets` | 4 | 1.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 277 | 33.3% |
| `references` | 203 | 24.4% |
| `related_to` | 197 | 23.7% |
| `implements_resource` | 52 | 6.2% |
| `depends_on` | 36 | 4.3% |
| `supersedes` | 33 | 4.0% |
| `implements` | 22 | 2.6% |
| `contains` | 12 | 1.4% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/agents/integration.md` | `agents` | 20 | 12 | 32 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 13 | 31 |
| 3 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 4 | `okf/agents/README.md` | `agents` | 16 | 50 | 66 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
