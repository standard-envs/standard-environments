# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-29T16:58:17.672173+00:00`
**Knowledge Base Root:** `okf`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 427 |
| **Total Edges** | 1025 |
| **Graph Density** | 0.005635 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 204 | 47.8% |
| `research` | 71 | 16.6% |
| `legacy` | 47 | 11.0% |
| `external` | 35 | 8.2% |
| `architectures` | 20 | 4.7% |
| `runbooks` | 16 | 3.7% |
| `adrs` | 11 | 2.6% |
| `root` | 7 | 1.6% |
| `schemas` | 6 | 1.4% |
| `datasets` | 4 | 0.9% |
| `agents` | 3 | 0.7% |
| `.github` | 3 | 0.7% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 390 | 38.0% |
| `references` | 254 | 24.8% |
| `related_to` | 210 | 20.5% |
| `implements_resource` | 62 | 6.0% |
| `depends_on` | 43 | 4.2% |
| `supersedes` | 32 | 3.1% |
| `implements` | 22 | 2.1% |
| `contains` | 12 | 1.2% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 19 | 15 | 34 |
| 2 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 23 | 41 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 12 | 27 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 19 | 33 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
