# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T15:53:05.433999+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 283 |
| **Total Edges** | 811 |
| **Graph Density** | 0.010162 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 104 | 36.7% |
| `legacy` | 53 | 18.7% |
| `external` | 49 | 17.3% |
| `agents` | 15 | 5.3% |
| `architectures` | 15 | 5.3% |
| `research` | 11 | 3.9% |
| `runbooks` | 11 | 3.9% |
| `adrs` | 8 | 2.8% |
| `root` | 7 | 2.5% |
| `schemas` | 6 | 2.1% |
| `datasets` | 4 | 1.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 266 | 32.8% |
| `related_to` | 197 | 24.3% |
| `references` | 193 | 23.8% |
| `implements_resource` | 52 | 6.4% |
| `depends_on` | 36 | 4.4% |
| `supersedes` | 33 | 4.1% |
| `implements` | 22 | 2.7% |
| `contains` | 12 | 1.5% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 12 | 30 |
| 2 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 3 | `okf/agents/integration.md` | `agents` | 17 | 10 | 27 |
| 4 | `okf/agents/README.md` | `agents` | 16 | 44 | 60 |
| 5 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 14 | 10 | 24 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
