# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T17:24:15.027097+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 286 |
| **Total Edges** | 747 |
| **Graph Density** | 0.009165 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`..`, `adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 111 | 38.8% |
| `legacy` | 45 | 15.7% |
| `research` | 38 | 13.3% |
| `external` | 33 | 11.5% |
| `architectures` | 19 | 6.6% |
| `runbooks` | 13 | 4.5% |
| `adrs` | 9 | 3.1% |
| `root` | 7 | 2.4% |
| `schemas` | 6 | 2.1% |
| `datasets` | 4 | 1.4% |
| `..` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 253 | 33.9% |
| `related_to` | 178 | 23.8% |
| `references` | 168 | 22.5% |
| `implements_resource` | 54 | 7.2% |
| `depends_on` | 39 | 5.2% |
| `supersedes` | 33 | 4.4% |
| `implements` | 22 | 2.9% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 15 | 33 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 10 | 25 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
