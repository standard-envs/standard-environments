---
type: concept
title: "Workflow-to-Model Package"
description: "A proposed package for a business that wants an open model to do one internal workflow: describe the workflow, assemble a benchmark, take a baseline, train on internal data, measure again, and keep the benchmark as the release check."
tags:
  - concept
  - strategy
  - package
  - enterprise
  - training
  - search
timestamp: "2026-10-04T16:40:00Z"
status: draft
sources: []
verified:
  by: "claude-opus-5-5"
  at: "2026-10-04T18:59:00Z"
  method: "This note is a proposal written from the owner's description on 2026-10-04; the steps are a plan, not built behaviour. The 'exists today' rows were checked the same day: the taxonomy counts and the Jev classifier against okf/datasets/dataset-taxonomy-publication.md, task search and forking on the development deployment's benchmark pages, custom benchmarks against okf/datasets/custom-benchmarks.md, self-hosted models on the Settings page, and the ge CLI's run and grade commands against cli/src/ge_cli/main.py. No workflow search, benchmark split, training recipe or deploy check was found in the code, so each is listed as to build. The held-out split and the notes on provider terms are the writer's additions to the owner's description. Revision of 2026-10-04: agent traces added as a second source of practice tasks, read from the trace-to-skill plugin's README and skill files. Library licences: the development deployment's datasets API returned license_expression UNKNOWN for all 222 benchmarks on 2026-10-04 (the field is filled at import by _dataset_readme_license in services/api/src/ge_api/services/harbor_dataset_curate.py); that the catalogue holds the licences elsewhere is the owner's statement and was not checked, and the APEX-Agents licence and intended-use sentence were read on huggingface.co/datasets/mercor/apex-agents the same day; no other benchmark's card was read. The CC-BY 4.0 wording was read on creativecommons.org/licenses/by/4.0/ on 2026-10-04, and the conditions that trigger attribution were read the same day in section 3(a)(1) of its legal code and section 4 of the Apache 2.0 text on apache.org. Revision of 2026-10-04 18:59Z: the final text was re-read in full; the taxonomy counts were re-read in okf/datasets/dataset-taxonomy-publication.md and the validate, run and grade commands in cli/src/ge_cli/main.py; the deployment pages were not re-opened. The split, validation, withheld-document and release-check steps are proposals written in answer to review findings on pull request 697, not built behaviour."
  status: pass
stale_after: "2027-01-04T00:00:00Z"
related:
  - "okf/strategy/vision-plan.md"
  - "okf/research/market-landscape-2026-10.md"
  - "okf/datasets/custom-benchmarks.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/architectures/self-hosted-model-relay.md"
depends_on: []
implements: []
supersedes: []
---

# Workflow-to-Model Package

Status: proposal, 4 October 2026. Nothing in the Steps section is built unless the table below says so. It belongs to Stage 2 of the [vision and plan](vision-plan.md).

## What it is

A package for a business that wants an open model, run on its own machines, to do one internal workflow. The business describes the workflow. The platform assembles a benchmark for it, measures candidate models, guides training on the business's own documents and data, and measures again. The benchmark then stays with the business as the test every later version of the model must pass.

## Who it is for

A small or medium-sized business that has a repeatable workflow, internal documents that describe how the work is done, and a reason to keep the model in-house: cost, privacy, or control over changes.

## Steps

1. **Describe.** The user writes what they want automated in plain language, for example "match supplier invoices to purchase orders and flag the exceptions".
2. **Assemble.** Search turns the description into a task set. A language model scores library tasks against the description, the user reviews the shortlist, and the chosen tasks are forked into a private custom benchmark.
3. **Split train and test.** The private benchmark is divided once into a training set, a small validation set and a held-out test set. The test set is the final evaluation. It is never trained on and never used to adjust training, because a model tuned on its own test overfits it and the score stops meaning anything. Whether forked library tasks may sit in the training set is open question 5. If they may not, the benchmark is divided into validation and test only, and the training set is filled at step 7.
4. **Choose and baseline.** Candidate open models run on the validation set, and one is chosen. Only the chosen model then runs on the test set, which gives its baseline. A frontier model can run beside the candidates as a reference for what is achievable.
5. **Teach the domain.** The chosen model continues pretraining on the business's internal documents and data, on the business's hardware or a hosted trainer.
6. **Measure.** The validation set runs again. The change from its baseline shows what the documents alone added, and the training is adjusted if it added little.
7. **Add training tasks of your own.** The business adds tasks built from its own work, and the model is meant to fit them closely. They come from two sources. A task-generation package turns internal documents into tasks. The trace-to-skill and skill2env packages turn the business's own agent traces into tested skills and then into tasks. These tasks are split before any training. Most join the training set. Reviewed ones that are set aside form a second test set, which never enters training and is scored separately. Before post-training, that set is scored with the original model and with the domain-taught one, which gives the workflow its own baseline. Set-aside tasks generated from documents the model was taught at step 5 measure how well it uses that material. To measure material it has not seen, the business keeps some documents out of step 5 and out of the training tasks, and generates the set-aside tasks only from those.
8. **Post-train.** The model trains on its graded attempts at the training tasks.
9. **Measure again.** The held-out test set runs for the first time since the baseline and gives the final score. The set-aside own tasks are scored again, and the change from their baseline shows what training added on the business's own work.
10. **Keep it.** The two test sets become the business's release check, run from the command line before each deploy. Each new batch of training data is checked on the validation set, so the test sets are not used to steer training. A business that retrains often adds fresh test tasks over time, because a test set consulted at every release slowly stops being unseen.

The package documents more than one training route (continued pretraining, supervised fine-tuning, training on graded runs) and says which fits which case.

## What exists and what must be built

| Piece | State | Status |
|---|---|---|
| Task library with labels | The Jev classifier labels every published task by domain and capability, and by environment where it is confident enough (12, 16 and 9 values) | Built |
| Keyword search | Search across benchmarks and inside task titles, summaries and tags | Built |
| Workflow search | Rank library tasks against a plain-language description | To build |
| Private benchmark from chosen tasks | Fork up to a whole benchmark into a private custom benchmark | Built |
| Train, validation and test split | A fixed split of a custom benchmark into training, validation and test tasks | To build |
| Baseline and repeat runs | Runs against several models, including self-hosted models through the relay | Built |
| Tasks from agent traces | trace-to-skill works as a plugin; skill2env is in review | Partly built |
| Task generation from documents | A plugin package | To build |
| Training recipes | Package content; training runs on the business's hardware with Unsloth, or on a partner's | To build |
| Deploy check | The `se` CLI runs and grades tasks on the user's machine; a pass or fail check for a deploy pipeline is not built | To build |

## Design notes

- **Keep the test set out of training.** A model trained on the tasks it is scored on reports an inflated score. Fixing the test set at step 3 keeps every later score comparable, and adjusting training against a validation set keeps the test score independent. Published benchmarks are not trained on as they stand: a user forks the tasks they want into a private benchmark, and that benchmark is what gets split.
- **Search can reuse the classifier.** Jev already reads each task to label it. The same task record and labels can narrow the library before a model scores the remaining tasks against the description.
- **Where the data lives.** When training runs on the business's own hardware, internal documents stay on its machines, and a self-hosted model reaches the platform through the relay. A hosted trainer would receive those documents, so that route needs its own data terms. Tasks generated from internal documents would be stored on the platform as private tasks, so an on-premises option is an open question.
- **Provider terms.** Training a model on its own graded attempts is how reinforcement learning works. Permission to train an open model and to use the result comes from that model's own licence. A provider's terms on training with outputs come into play only when a closed frontier model generates the training tasks, produces the training runs or grades them. Closed models remain usable for the baseline. The clauses are in the [market landscape note](../research/market-landscape-2026-10.md).
- **Library licences.** A forked task keeps its source licence. Its attribution and notice terms apply when a fork is shared or redistributed (CC-BY 4.0 ties them to sharing, Apache 2.0 to redistribution), and its terms on use apply to tasks that enter the training set. The owner says most library sources are Apache-licensed, with Creative Commons the strictest, and reads those licences as allowing that use. The one card checked, Mercor's APEX-Agents, is CC-BY 4.0 and also says the set is "intended exclusively for model evaluation"; which statement governs is not settled here. The platform's benchmark listing shows every licence as unknown today, and that fault is being traced. The platform shows the licence and leaves the choice to the user.

## Open questions

1. Price and form: a fixed-price package, a subscription, or a service delivered with community builders.
2. Who runs the training: the business with a local recipe, or a hosted partner.
3. How many tasks a benchmark needs before a baseline is meaningful for one workflow.
4. Whether the platform offers an on-premises or private-cloud deployment for businesses that cannot store tasks outside.
5. Whether forked library tasks are split into training and test, or kept as the test set with training done only on the business's own tasks. The owner expects to settle this when the training step is built.
