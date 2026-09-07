# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-07T14:45:20.714737+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 236 |
| **Total Edges** | 683 |
| **Graph Density** | 0.012315 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 95 | 40.3% |
| `legacy` | 44 | 18.6% |
| `external` | 30 | 12.7% |
| `architectures` | 18 | 7.6% |
| `runbooks` | 12 | 5.1% |
| `research` | 11 | 4.7% |
| `adrs` | 9 | 3.8% |
| `root` | 7 | 3.0% |
| `schemas` | 6 | 2.5% |
| `datasets` | 4 | 1.7% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 230 | 33.7% |
| `related_to` | 172 | 25.2% |
| `references` | 135 | 19.8% |
| `implements_resource` | 53 | 7.8% |
| `depends_on` | 38 | 5.6% |
| `supersedes` | 33 | 4.8% |
| `implements` | 22 | 3.2% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 10 | 25 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
