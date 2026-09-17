# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-17T03:37:53.504375+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 365 |
| **Total Edges** | 894 |
| **Graph Density** | 0.006729 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 149 | 40.8% |
| `research` | 71 | 19.5% |
| `legacy` | 47 | 12.9% |
| `external` | 35 | 9.6% |
| `architectures` | 19 | 5.2% |
| `runbooks` | 14 | 3.8% |
| `adrs` | 9 | 2.5% |
| `root` | 7 | 1.9% |
| `schemas` | 6 | 1.6% |
| `datasets` | 4 | 1.1% |
| `agents` | 3 | 0.8% |
| `.github` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 311 | 34.8% |
| `references` | 228 | 25.5% |
| `related_to` | 191 | 21.4% |
| `implements_resource` | 57 | 6.4% |
| `depends_on` | 40 | 4.5% |
| `supersedes` | 33 | 3.7% |
| `implements` | 22 | 2.5% |
| `contains` | 12 | 1.3% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 21 | 39 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 13 | 31 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 11 | 26 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
