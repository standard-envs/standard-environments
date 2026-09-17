# OKF Structural Knowledge Graph Report

<<<<<<< HEAD
<<<<<<< HEAD
**Extracted At:** `2026-09-17T01:13:31.822991+00:00`
=======
**Extracted At:** `2026-09-17T00:19:05.560934+00:00`
>>>>>>> a7ceb334 (okf: attest notes for PR 422 r1)
=======
**Extracted At:** `2026-09-17T00:30:25.793417+00:00`
>>>>>>> 8e4abf63 (okf: attest notes for PR 422 r2)
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 361 |
| **Total Edges** | 887 |
| **Graph Density** | 0.006825 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 11 (`.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 145 | 40.2% |
| `research` | 71 | 19.7% |
| `legacy` | 47 | 13.0% |
| `external` | 35 | 9.7% |
| `architectures` | 19 | 5.3% |
| `runbooks` | 14 | 3.9% |
| `adrs` | 9 | 2.5% |
| `root` | 7 | 1.9% |
| `schemas` | 6 | 1.7% |
| `datasets` | 4 | 1.1% |
| `agents` | 3 | 0.8% |
| `.github` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 304 | 34.3% |
| `references` | 228 | 25.7% |
| `related_to` | 191 | 21.5% |
| `implements_resource` | 57 | 6.4% |
| `depends_on` | 40 | 4.5% |
| `supersedes` | 33 | 3.7% |
| `implements` | 22 | 2.5% |
| `contains` | 12 | 1.4% |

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
