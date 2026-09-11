# OKF Structural Knowledge Graph Report

**Extracted At:** `2026-09-11T19:57:54.373955+00:00`
**Knowledge Base Root:** `.`
**Graph Name:** `general-environments-okf-graph` (`v0.2.0`)

---

## 1. Graph Metrics Overview

| Metric | Value |
| :--- | :--- |
| **Total Nodes** | 347 |
| **Total Edges** | 856 |
| **Graph Density** | 0.007130 |
| **Directed Acyclic Graph (DAG)** | ✅ Yes |
| **Active Domains** | 12 (`..`, `.github`, `adrs`, `agents`, `architectures`, `codebase`, `datasets`, `legacy`, `research`, `root`, `runbooks`, `schemas`) |

---

## 2. Concept Domain Distribution

| Domain | Node Count | Percentage |
| :--- | :---: | :---: |
| `codebase` | 129 | 37.2% |
| `research` | 70 | 20.2% |
| `legacy` | 45 | 13.0% |
| `external` | 35 | 10.1% |
| `architectures` | 19 | 5.5% |
| `runbooks` | 14 | 4.0% |
| `adrs` | 9 | 2.6% |
| `root` | 7 | 2.0% |
| `schemas` | 6 | 1.7% |
| `..` | 5 | 1.4% |
| `datasets` | 4 | 1.2% |
| `agents` | 3 | 0.9% |
| `.github` | 1 | 0.3% |

---

## 3. Edge Relations Breakdown

| Relation Type | Count | Percentage |
| :--- | :---: | :---: |
| `sources_from` | 280 | 32.7% |
| `references` | 226 | 26.4% |
| `related_to` | 188 | 22.0% |
| `implements_resource` | 56 | 6.5% |
| `depends_on` | 40 | 4.7% |
| `supersedes` | 33 | 3.9% |
| `implements` | 22 | 2.6% |
| `contains` | 11 | 1.3% |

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
