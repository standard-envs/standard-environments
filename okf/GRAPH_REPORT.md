# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-15T19:57:53.112245+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 358 |
| **Total Edges** | 890 |
| **Graph Density** | 0.006964 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 142 | 39.7% |
| `research` | 71 | 19.8% |
| `legacy` | 47 | 13.1% |
| `external` | 35 | 9.8% |
| `architectures` | 19 | 5.3% |
| `runbooks` | 14 | 3.9% |
| `adrs` | 9 | 2.5% |
| `root` | 7 | 2.0% |
| `schemas` | 6 | 1.7% |
| `datasets` | 4 | 1.1% |
| `agents` | 3 | 0.8% |
| `.github` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 307 | 34.5% |
| `references` | 228 | 25.6% |
| `related_to` | 191 | 21.5% |
| `implements_resource` | 57 | 6.4% |
| `depends_on` | 40 | 4.5% |
| `supersedes` | 33 | 3.7% |
| `implements` | 22 | 2.5% |
| `contains` | 12 | 1.3% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 18 | 36 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 13 | 31 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 11 | 26 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
