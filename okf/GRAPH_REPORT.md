# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-10T22:38:49.917246+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 329 |
| **Total Edges** | 818 |
| **Graph Density** | 0.007580 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`..`, `adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 118 | 35.9% |
| `research` | 70 | 21.3% |
| `legacy` | 45 | 13.7% |
| `external` | 35 | 10.6% |
| `architectures` | 19 | 5.8% |
| `runbooks` | 13 | 4.0% |
| `adrs` | 9 | 2.7% |
| `root` | 7 | 2.1% |
| `schemas` | 6 | 1.8% |
| `datasets` | 4 | 1.2% |
| `..` | 3 | 0.9% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 264 | 32.3% |
| `references` | 216 | 26.4% |
| `related_to` | 179 | 21.9% |
| `implements_resource` | 55 | 6.7% |
| `depends_on` | 39 | 4.8% |
| `supersedes` | 33 | 4.0% |
| `implements` | 22 | 2.7% |
| `contains` | 10 | 1.2% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 18 | 36 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 11 | 26 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
