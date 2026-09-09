# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T19:06:29.103698+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 299 |
| **Total Edges** | 845 |
| **Graph Density** | 0.009484 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 115 | 38.5% |
| `legacy` | 58 | 19.4% |
| `external` | 49 | 16.4% |
| `agents` | 15 | 5.0% |
| `architectures` | 15 | 5.0% |
| `research` | 11 | 3.7% |
| `runbooks` | 11 | 3.7% |
| `adrs` | 8 | 2.7% |
| `root` | 7 | 2.3% |
| `schemas` | 6 | 2.0% |
| `datasets` | 4 | 1.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 286 | 33.8% |
| `references` | 207 | 24.5% |
| `related_to` | 197 | 23.3% |
| `implements_resource` | 52 | 6.2% |
| `depends_on` | 36 | 4.3% |
| `supersedes` | 33 | 3.9% |
| `implements` | 22 | 2.6% |
| `contains` | 12 | 1.4% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/agents/integration.md` | `agents` | 22 | 16 | 38 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 14 | 32 |
| 3 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 4 | `okf/agents/README.md` | `agents` | 16 | 52 | 68 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
