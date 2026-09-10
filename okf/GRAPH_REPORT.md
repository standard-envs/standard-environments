# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-10T01:14:10.740784+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 324 |
| **Total Edges** | 807 |
| **Graph Density** | 0.007711 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`..`, `adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 115 | 35.5% |
| `research` | 70 | 21.6% |
| `legacy` | 45 | 13.9% |
| `external` | 33 | 10.2% |
| `architectures` | 19 | 5.9% |
| `runbooks` | 13 | 4.0% |
| `adrs` | 9 | 2.8% |
| `root` | 7 | 2.2% |
| `schemas` | 6 | 1.9% |
| `datasets` | 4 | 1.2% |
| `..` | 3 | 0.9% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 259 | 32.1% |
| `references` | 210 | 26.0% |
| `related_to` | 179 | 22.2% |
| `implements_resource` | 55 | 6.8% |
| `depends_on` | 39 | 4.8% |
| `supersedes` | 33 | 4.1% |
| `implements` | 22 | 2.7% |
| `contains` | 10 | 1.2% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 16 | 34 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 10 | 25 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
