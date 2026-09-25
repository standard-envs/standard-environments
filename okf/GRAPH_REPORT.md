# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-27T19:03:47.175506+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 411 |
| **Total Edges** | 976 |
| **Graph Density** | 0.005792 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 192 | 46.7% |
| `research` | 71 | 17.3% |
| `legacy` | 47 | 11.4% |
| `external` | 35 | 8.5% |
| `architectures` | 20 | 4.9% |
| `runbooks` | 15 | 3.6% |
| `adrs` | 10 | 2.4% |
| `root` | 7 | 1.7% |
| `schemas` | 6 | 1.5% |
| `datasets` | 4 | 1.0% |
| `agents` | 3 | 0.7% |
| `.github` | 1 | 0.2% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 367 | 37.6% |
| `references` | 242 | 24.8% |
| `related_to` | 200 | 20.5% |
| `implements_resource` | 60 | 6.1% |
| `depends_on` | 41 | 4.2% |
| `supersedes` | 32 | 3.3% |
| `implements` | 22 | 2.3% |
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
