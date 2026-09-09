# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T18:42:03.948311+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 297 |
| **Total Edges** | 843 |
| **Graph Density** | 0.009589 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 113 | 38.0% |
| `legacy` | 58 | 19.5% |
| `external` | 49 | 16.5% |
| `agents` | 15 | 5.1% |
| `architectures` | 15 | 5.1% |
| `research` | 11 | 3.7% |
| `runbooks` | 11 | 3.7% |
| `adrs` | 8 | 2.7% |
| `root` | 7 | 2.4% |
| `schemas` | 6 | 2.0% |
| `datasets` | 4 | 1.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 284 | 33.7% |
| `references` | 207 | 24.6% |
| `related_to` | 197 | 23.4% |
| `implements_resource` | 52 | 6.2% |
| `depends_on` | 36 | 4.3% |
| `supersedes` | 33 | 3.9% |
| `implements` | 22 | 2.6% |
| `contains` | 12 | 1.4% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/agents/integration.md` | `agents` | 22 | 15 | 37 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 14 | 32 |
| 3 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 4 | `okf/agents/README.md` | `agents` | 16 | 52 | 68 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
