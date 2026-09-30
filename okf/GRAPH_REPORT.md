# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-30T13:13:35.569955+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 441 |
| **Total Edges** | 1047 |
| **Graph Density** | 0.005396 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 216 | 49.0% |
| `research` | 71 | 16.1% |
| `legacy` | 47 | 10.7% |
| `external` | 35 | 7.9% |
| `architectures` | 20 | 4.5% |
| `runbooks` | 17 | 3.9% |
| `adrs` | 11 | 2.5% |
| `root` | 7 | 1.6% |
| `schemas` | 6 | 1.4% |
| `datasets` | 4 | 0.9% |
| `.github` | 4 | 0.9% |
| `agents` | 3 | 0.7% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 404 | 38.6% |
| `references` | 257 | 24.5% |
| `related_to` | 213 | 20.3% |
| `implements_resource` | 63 | 6.0% |
| `depends_on` | 44 | 4.2% |
| `supersedes` | 32 | 3.1% |
| `implements` | 22 | 2.1% |
| `contains` | 12 | 1.1% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 19 | 15 | 34 |
| 2 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 23 | 41 |
| 3 | `okf/architectures/gcp-control-plane.md` | `architectures` | 15 | 18 | 33 |
| 4 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 12 | 27 |
| 5 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 19 | 33 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
