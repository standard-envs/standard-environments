# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-08T17:59:16.694668+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 252 |
| **Total Edges** | 740 |
| **Graph Density** | 0.011699 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 85 | 33.7% |
| `external` | 49 | 19.4% |
| `legacy` | 43 | 17.1% |
| `architectures` | 15 | 6.0% |
| `agents` | 13 | 5.2% |
| `research` | 11 | 4.4% |
| `runbooks` | 11 | 4.4% |
| `adrs` | 8 | 3.2% |
| `root` | 7 | 2.8% |
| `schemas` | 6 | 2.4% |
| `datasets` | 4 | 1.6% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 233 | 31.5% |
| `related_to` | 189 | 25.5% |
| `references` | 165 | 22.3% |
| `implements_resource` | 52 | 7.0% |
| `depends_on` | 36 | 4.9% |
| `supersedes` | 33 | 4.5% |
| `implements` | 22 | 3.0% |
| `contains` | 10 | 1.4% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 12 | 30 |
| 2 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 3 | `okf/agents/integration.md` | `agents` | 15 | 7 | 22 |
| 4 | `okf/agents/README.md` | `agents` | 14 | 36 | 50 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
