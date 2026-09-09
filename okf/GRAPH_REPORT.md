# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-09T22:54:38.529461+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 318 |
| **Total Edges** | 794 |
| **Graph Density** | 0.007877 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`..`, `adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 111 | 34.9% |
| `research` | 70 | 22.0% |
| `legacy` | 45 | 14.2% |
| `external` | 33 | 10.4% |
| `architectures` | 19 | 6.0% |
| `runbooks` | 13 | 4.1% |
| `adrs` | 9 | 2.8% |
| `root` | 7 | 2.2% |
| `schemas` | 6 | 1.9% |
| `datasets` | 4 | 1.3% |
| `..` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 255 | 32.1% |
| `references` | 201 | 25.3% |
| `related_to` | 179 | 22.5% |
| `implements_resource` | 55 | 6.9% |
| `depends_on` | 39 | 4.9% |
| `supersedes` | 33 | 4.2% |
| `implements` | 22 | 2.8% |
| `contains` | 10 | 1.3% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 18 | 15 | 33 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 10 | 25 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/content-addressed-storage.md` | `architectures` | 14 | 11 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
