# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-10T18:32:18.033224+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 326 |
| **Total Edges** | 813 |
| **Graph Density** | 0.007673 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`..`, `adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 115 | 35.3% |
| `research` | 70 | 21.5% |
| `legacy` | 45 | 13.8% |
| `external` | 35 | 10.7% |
| `architectures` | 19 | 5.8% |
| `runbooks` | 13 | 4.0% |
| `adrs` | 9 | 2.8% |
| `root` | 7 | 2.1% |
| `schemas` | 6 | 1.8% |
| `datasets` | 4 | 1.2% |
| `..` | 3 | 0.9% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 259 | 31.9% |
| `references` | 216 | 26.6% |
| `related_to` | 179 | 22.0% |
| `implements_resource` | 55 | 6.8% |
| `depends_on` | 39 | 4.8% |
| `supersedes` | 33 | 4.1% |
| `implements` | 22 | 2.7% |
| `contains` | 10 | 1.2% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 18 | 36 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 10 | 25 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
