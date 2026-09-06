# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-06T00:09:09.530230+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 230 |
| **Total Edges** | 666 |
| **Graph Density** | 0.012645 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 9 (`adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 91 | 39.6% |
| `legacy` | 43 | 18.7% |
| `external` | 30 | 13.0% |
| `architectures` | 18 | 7.8% |
| `runbooks` | 12 | 5.2% |
| `research` | 11 | 4.8% |
| `adrs` | 8 | 3.5% |
| `root` | 7 | 3.0% |
| `schemas` | 6 | 2.6% |
| `datasets` | 4 | 1.7% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 219 | 32.9% |
| `related_to` | 170 | 25.5% |
| `references` | 133 | 20.0% |
| `implements_resource` | 52 | 7.8% |
| `depends_on` | 37 | 5.6% |
| `supersedes` | 33 | 5.0% |
| `implements` | 22 | 3.3% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 16 | 14 | 30 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 10 | 25 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
