# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-13T16:39:24.465635+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 348 |
| **Total Edges** | 866 |
| **Graph Density** | 0.007171 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 132 | 37.9% |
| `research` | 71 | 20.4% |
| `legacy` | 47 | 13.5% |
| `external` | 35 | 10.1% |
| `architectures` | 19 | 5.5% |
| `runbooks` | 14 | 4.0% |
| `adrs` | 9 | 2.6% |
| `root` | 7 | 2.0% |
| `schemas` | 6 | 1.7% |
| `datasets` | 4 | 1.1% |
| `agents` | 3 | 0.9% |
| `.github` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 284 | 32.8% |
| `references` | 228 | 26.3% |
| `related_to` | 190 | 21.9% |
| `implements_resource` | 57 | 6.6% |
| `depends_on` | 40 | 4.6% |
| `supersedes` | 33 | 3.8% |
| `implements` | 22 | 2.5% |
| `contains` | 12 | 1.4% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 18 | 36 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 18 | 12 | 30 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 11 | 26 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
