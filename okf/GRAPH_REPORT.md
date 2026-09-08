# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-08T20:35:45.943287+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 254 |
| **Total Edges** | 706 |
| **Graph Density** | 0.010986 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 10 (`..`, `adrs`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 108 | 42.5% |
| `legacy` | 44 | 17.3% |
| `external` | 33 | 13.0% |
| `architectures` | 18 | 7.1% |
| `runbooks` | 13 | 5.1% |
| `research` | 11 | 4.3% |
| `adrs` | 9 | 3.5% |
| `root` | 7 | 2.8% |
| `schemas` | 6 | 2.4% |
| `datasets` | 4 | 1.6% |
| `..` | 1 | 0.4% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 250 | 35.4% |
| `related_to` | 173 | 24.5% |
| `references` | 137 | 19.4% |
| `implements_resource` | 53 | 7.5% |
| `depends_on` | 38 | 5.4% |
| `supersedes` | 33 | 4.7% |
| `implements` | 22 | 3.1% |

---

## 4. Top Hub Concepts (Highest Centrality)

| Rank | Concept ID | Domain | In-Deg | Out-Deg | Total Deg |
| :---: | :--- | :--- | :---: | :---: | :---: |
| 1 | `okf/architectures/two-vm-gcp-batch.md` | `architectures` | 17 | 15 | 32 |
| 2 | `okf/architectures/harbor-harness-matrix.md` | `architectures` | 16 | 11 | 27 |
| 3 | `okf/adrs/adr-0003-provider-neutral-model-gateway.md` | `adrs` | 15 | 10 | 25 |
| 4 | `okf/architectures/oidc-byok-vaulting.md` | `architectures` | 14 | 18 | 32 |
| 5 | `okf/architectures/conversion-import-boundary.md` | `architectures` | 13 | 12 | 25 |

---

## 5. Orphan Concepts & Integrity Alerts

✅ **No orphan concepts found.** All concepts are connected via structural edges or indices.
