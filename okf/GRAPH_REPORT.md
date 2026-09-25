# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-25T17:48:33.293263+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 396 |
| **Total Edges** | 935 |
| **Graph Density** | 0.005977 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 179 | 45.2% |
| `research` | 71 | 17.9% |
| `legacy` | 47 | 11.9% |
| `external` | 35 | 8.8% |
| `architectures` | 20 | 5.1% |
| `runbooks` | 14 | 3.5% |
| `adrs` | 9 | 2.3% |
| `root` | 7 | 1.8% |
| `schemas` | 6 | 1.5% |
| `datasets` | 4 | 1.0% |
| `agents` | 3 | 0.8% |
| `.github` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 348 | 37.2% |
| `references` | 230 | 24.6% |
| `related_to` | 193 | 20.6% |
| `implements_resource` | 58 | 6.2% |
| `depends_on` | 40 | 4.3% |
| `supersedes` | 32 | 3.4% |
| `implements` | 22 | 2.4% |
| `contains` | 12 | 1.3% |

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
