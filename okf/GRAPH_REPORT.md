# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-08T19:17:38.813005+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 242 |
| **Total Edges** | 690 |
| **Graph Density** | 0.011831 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`..`, `adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 99 | 40.9% |
| `legacy` | 44 | 18.2% |
| `external` | 31 | 12.8% |
| `architectures` | 18 | 7.4% |
| `runbooks` | 12 | 5.0% |
| `research` | 11 | 4.5% |
| `adrs` | 9 | 3.7% |
| `root` | 7 | 2.9% |
| `schemas` | 6 | 2.5% |
| `datasets` | 4 | 1.7% |
| `..` | 1 | 0.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 235 | 34.1% |
| `related_to` | 172 | 24.9% |
| `references` | 137 | 19.9% |
| `implements_resource` | 53 | 7.7% |
| `depends_on` | 38 | 5.5% |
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
