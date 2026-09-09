# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T14:32:05.893907+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 281 |
| **Total Edges** | 734 |
| **Graph Density** | 0.009329 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`..`, `adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 108 | 38.4% |
| `legacy` | 44 | 15.7% |
| `research` | 38 | 13.5% |
| `external` | 33 | 11.7% |
| `architectures` | 18 | 6.4% |
| `runbooks` | 13 | 4.6% |
| `adrs` | 9 | 3.2% |
| `root` | 7 | 2.5% |
| `schemas` | 6 | 2.1% |
| `datasets` | 4 | 1.4% |
| `..` | 1 | 0.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 250 | 34.1% |
| `related_to` | 173 | 23.6% |
| `references` | 165 | 22.5% |
| `implements_resource` | 53 | 7.2% |
| `depends_on` | 38 | 5.2% |
| `supersedes` | 33 | 4.5% |
| `implements` | 22 | 3.0% |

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
