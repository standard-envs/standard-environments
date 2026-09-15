# OKF Structural Knowledge Graph Report

<<<<<<< HEAD
**Extracted At:** `2026-09-15T20:18:15.951469+00:00`
=======
**Extracted At:** `2026-09-15T21:22:05.334398+00:00`
>>>>>>> origin/main
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
<<<<<<< HEAD
| **Total Nodes** | 358 |
| **Total Edges** | 890 |
| **Graph Density** | 0.006964 |
=======
| **Total Nodes** | 356 |
| **Total Edges** | 882 |
| **Graph Density** | 0.006979 |
>>>>>>> origin/main
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
<<<<<<< HEAD
| `codebase` | 142 | 39.7% |
| `research` | 71 | 19.8% |
| `legacy` | 47 | 13.1% |
=======
| `codebase` | 140 | 39.3% |
| `research` | 71 | 19.9% |
| `legacy` | 47 | 13.2% |
>>>>>>> origin/main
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
<<<<<<< HEAD
| `sources_from` | 307 | 34.5% |
| `references` | 228 | 25.6% |
| `related_to` | 191 | 21.5% |
| `implements_resource` | 57 | 6.4% |
=======
| `sources_from` | 299 | 33.9% |
| `references` | 228 | 25.9% |
| `related_to` | 191 | 21.7% |
| `implements_resource` | 57 | 6.5% |
>>>>>>> origin/main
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
