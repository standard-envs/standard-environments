# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T00:46:32.699299+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 277 |
| **Total Edges** | 799 |
| **Graph Density** | 0.010451 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 99 | 35.7% |
| `legacy` | 52 | 18.8% |
| `external` | 49 | 17.7% |
| `agents` | 15 | 5.4% |
| `architectures` | 15 | 5.4% |
| `research` | 11 | 4.0% |
| `runbooks` | 11 | 4.0% |
| `adrs` | 8 | 2.9% |
| `root` | 7 | 2.5% |
| `schemas` | 6 | 2.2% |
| `datasets` | 4 | 1.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 259 | 32.4% |
| `related_to` | 197 | 24.7% |
| `references` | 188 | 23.5% |
| `implements_resource` | 52 | 6.5% |
| `depends_on` | 36 | 4.5% |
| `supersedes` | 33 | 4.1% |
| `implements` | 22 | 2.8% |
| `contains` | 12 | 1.5% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 12 | 30 |
| 2 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 3 | `okf/agents/integration.md` | `agents` | 17 | 9 | 26 |
| 4 | `okf/agents/README.md` | `agents` | 16 | 42 | 58 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
