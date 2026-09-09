# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T18:25:16.957539+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 295 |
| **Total Edges** | 840 |
| **Graph Density** | 0.009685 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 111 | 37.6% |
| `legacy` | 58 | 19.7% |
| `external` | 49 | 16.6% |
| `agents` | 15 | 5.1% |
| `architectures` | 15 | 5.1% |
| `research` | 11 | 3.7% |
| `runbooks` | 11 | 3.7% |
| `adrs` | 8 | 2.7% |
| `root` | 7 | 2.4% |
| `schemas` | 6 | 2.0% |
| `datasets` | 4 | 1.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 282 | 33.6% |
| `references` | 206 | 24.5% |
| `related_to` | 197 | 23.5% |
| `implements_resource` | 52 | 6.2% |
| `depends_on` | 36 | 4.3% |
| `supersedes` | 33 | 3.9% |
| `implements` | 22 | 2.6% |
| `contains` | 12 | 1.4% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/agents/integration.md` | `agents` | 21 | 14 | 35 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 14 | 32 |
| 3 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 4 | `okf/agents/README.md` | `agents` | 16 | 52 | 68 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
