# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-23T13:39:06.533249+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 384 |
| **Total Edges** | 921 |
| **Graph Density** | 0.006262 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 168 | 43.8% |
| `research` | 71 | 18.5% |
| `legacy` | 47 | 12.2% |
| `external` | 35 | 9.1% |
| `architectures` | 19 | 4.9% |
| `runbooks` | 14 | 3.6% |
| `adrs` | 9 | 2.3% |
| `root` | 7 | 1.8% |
| `schemas` | 6 | 1.6% |
| `datasets` | 4 | 1.0% |
| `agents` | 3 | 0.8% |
| `.github` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 338 | 36.7% |
| `references` | 228 | 24.8% |
| `related_to` | 191 | 20.7% |
| `implements_resource` | 57 | 6.2% |
| `depends_on` | 40 | 4.3% |
| `supersedes` | 33 | 3.6% |
| `implements` | 22 | 2.4% |
| `contains` | 12 | 1.3% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 23 | 41 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 14 | 32 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 11 | 26 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 19 | 33 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
