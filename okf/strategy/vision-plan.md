---
type: concept
title: "General Environments: Vision and Plan"
description: "What General Environments is for, what is built, how it sits beside Harbor, Prime Intellect and HUD, and the staged plan from a community platform to a market for agent tasks."
tags:
  - concept
  - strategy
  - vision
  - roadmap
  - positioning
timestamp: "2026-10-04T15:26:18Z"
status: draft
sources: []
verified:
  by: "claude-opus-5-5"
  at: "2026-10-04T16:50:00Z"
  method: "Product status rows read on the development deployment on 2026-10-04 (benchmark library, My tasks, Agents and harnesses, Runs, Registry, Settings pages) and against README.md, okf/datasets/custom-benchmarks.md and the open pull requests 678 to 689. Campaigns, export and post-training were searched for in web/src and services/api/src and not found, so they are listed as planned. Market and competitor statements are carried from okf/research/market-landscape-2026-10.md, which records each source and which claims were re-read on the live page. The staged plan, the business model and the open decisions are the owner's direction and proposals, not verified facts. Revision of 2026-10-04: the opening follows the copy read on general-environments.ai that day; the providers named as working today (Codex, Antigravity, OpenAI, DeepSeek) are the owner's statement, and the refused Gemini subscription pair was read in packages/ge-core/src/ge_core/models/credential.py; the two-to-four launch comparison and pinned harness releases were read in okf/architectures/run-submission.md and okf/architectures/harness-release-catalog.md; harness building, workflow search, the held-out split and the deploy check were not found in the code and are listed as planned."
  status: pass
stale_after: "2027-01-04T00:00:00Z"
related:
  - "okf/research/market-landscape-2026-10.md"
  - "okf/datasets/custom-benchmarks.md"
  - "okf/datasets/benchmark-suites.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/datasets/harbor-task-shape.md"
  - "okf/strategy/workflow-to-model-package.md"
  - "okf/architectures/harness-release-catalog.md"
  - "okf/architectures/run-submission.md"
depends_on: []
implements: []
supersedes: []
---

# General Environments: Vision and Plan

Version 2, 4 October 2026. Product status was checked on the development deployment on that date. Market figures and their sources are in the [market landscape note](../research/market-landscape-2026-10.md).

## Summary

General Environments is a place to build and run agent evaluations within a community. Anyone can look inside a published task to see how it was made, fork it, fix it, or build a benchmark for their own use case, in a browser. They run any model and harness on any task with the subscriptions and API keys they already have, or with a local model on their own machine, and they can build and test a harness of their own. It is built on [Harbor](https://github.com/harbor-framework/harbor), the open-source evaluation framework, so every task is a standard Harbor task.

The plan has two parts. The first is a community where people learn agent evaluation by doing it, and where a well-built task is something a non-researcher can produce. The second follows from the first. Once that community produces tasks that labs and enterprises want, the platform adds a market where tasks are requested, sold and commissioned, and keeps a small share of each sale.

The same task format later extends from text and code to robotics, video and audio.

## The gap

- **Evaluation tooling is written for researchers.** Of eighteen open and community platforms checked, none lets a non-researcher author an agentic task in a browser. Harbor's registry announcement says "We don't anticipate that task development itself happens in the registry". Prime Intellect's site describes "One CLI loop: init, develop, eval, push".
- **Benchmarks arrive as whole corpora.** A newcomer who wants to learn how a good task is built has no place to open one, see its parts, change it and run it again.
- **Capable builders have no route in.** A domain expert or engineer who could write hard, checkable tasks can today only do so as a contractor inside a data vendor's closed pipeline.
- **Paid supply is closed.** Labs buy tasks through managed vendors and gated marketplaces. The open side of the field is unpaid or paid by small bounties from a single sponsor.

## What General Environments is

A task is four parts: an environment, a goal, verifiers that check what the agent did, and a harness the agent runs in. The platform makes that unit visible and editable in a browser.

- **Learn.** Every published benchmark is split into its tasks. Each task opens to show its instruction, environment, grading criteria and every run recorded against it.
- **Run.** Pick tasks, harnesses and models, and run them on isolated machines. Model calls use the user's own subscription through the vendor's CLI, an API key from a model or inference provider, or a model served from their own hardware.
- **Build.** Fork a task or a whole benchmark into a private benchmark, edit it, or write a new task in the workbench. A validity gate checks that a task is solvable and is not passed by doing nothing.
- **Experiment with harnesses.** Run the same tasks under different harnesses and harness versions side by side. Building a custom harness with the user's own coding CLI is planned.
- **Compare.** Trajectories, per-criterion grades, failure-mode views and leaderboards show what a run did and how models differ on a task.

Harbor owns execution and grading. General Environments owns the browser product around it: the library, authoring, credentials, hosted execution, diagnostics and, later, the market.

## What exists today

| Capability | State on 4 October 2026 | Status |
|---|---|---|
| Benchmark library | 222 published benchmarks, each split into tasks with domain and capability labels, run history and a leaderboard | Built |
| Harness library | 67 agent harnesses listed (Harbor built-ins and benchmark authors' own agents), each with an integration status | Built |
| Runs | One task or a benchmark selection against several harnesses, models and judges; 3,371 runs recorded | Built |
| Model access | Subscriptions through the vendor's own CLI (Codex and Antigravity today) and API keys (OpenAI and DeepSeek today), held in a vault; a budgeted gateway with one key per job | Built; more providers being added |
| Local models | LM Studio, Ollama, vLLM or a LiteLLM proxy on the user's hardware, joined through a platform relay | Built |
| Execution | Local Docker and isolated cloud machines | Built |
| Fork and extend | Fork tasks or a whole benchmark into a private custom benchmark, edit, save versions, run | Built |
| Authoring workbench | Draft, validate, run the validity gate, submit for review | Built |
| Harness comparison | Two to four launches side by side on the same tasks, with a pinned release per harness CLI | Built |
| Diagnostics | Live trajectories, per-criterion grades, failure modes, hint ladder, fork comparison | Built |
| Skill to task (skill2env) | Turn an existing agent skill into private Harbor tasks | In review |
| Custom harness building | Build a harness with the user's own coding CLI from the library's examples, then run it beside the others | Planned |
| Workflow search | Describe a workflow and get a benchmark assembled from matching tasks | Planned |
| Component registry | One publishing flow for apps, reward functions, harnesses and interface modules | Preview |
| Public sharing of custom benchmarks | Custom benchmarks are private to their owner | Planned |
| Shared-cost runs, result export, training handoff | Named on the public coming-soon page; not built | Planned |
| Access | Invite-only; sign-in is wired and production authorization is still gated | In progress |

## Model access

Model calls are paid with the user's own credentials. There are three routes.

- **Subscriptions.** A subscription the user already pays for runs through that vendor's own CLI as the harness. Codex with a ChatGPT subscription and Antigravity work today. Such a run has no per-token bill, and the subscription's own usage limits apply.
- **API keys and inference providers.** OpenAI and DeepSeek keys work today. Other model and inference providers are being added.
- **Local models.** A model served from the user's own hardware joins through the relay, with no model cost.

Evaluation runs use many tokens, and where a provider offers both, a subscription usually costs less than per-token billing. Harbor documents one subscription token and Prime Intellect documents none.

A provider's subscription route is offered only after its terms and its technical route are confirmed. Gemini subscription sign-in is refused on that basis.

## Harness building and experimentation

A harness is the program that drives a model through a task: its loop, tools, prompts and context handling. A score depends on the harness as well as the model, so the harness is worth testing in its own right.

- **Today.** The library lists 67 harnesses with their source and integration notes. A run can pin a release of a harness CLI, and a comparison runs two to four configurations side by side on the same tasks.
- **Planned.** A harness-building package. The user opens their own coding CLI, loads the package, and has the agent write or modify a harness using the library's harnesses as examples. The platform runs the new harness on chosen tasks beside the existing ones, and the user repeats until it scores better. Finished harnesses publish through the component registry.

This is the next area of work after skill2env.

## Two examples

A hobbyist wants a local model that is good at home repair. An accounting firm wants an open model, run on its own servers, to prepare month-end reconciliations.

| Step | Hobbyist | Business | Status |
|---|---|---|---|
| Assemble a benchmark | Fork `mercor/ace-diy` and add tasks from planned repairs | Describe the workflow; search gathers matching tasks, such as those in `apex-accounting`, into a private benchmark | Forking and private benchmarks built; workflow search planned |
| Hold tasks back | Keep the added tasks private as a clean test | Split once into a training set and a held-out set | Private tasks built; split planned |
| Baseline | Run frontier models and the local model | Run candidate open models on the held-out set | Built |
| Teach the domain | Continue pretraining on purchased DIY books | Continue pretraining on internal documents and data | Runs on the user's hardware; recipe planned as a package |
| Add practice tasks | Generate about 2,000 tasks from the books | Generate tasks from internal documents | Planned package |
| Post-train and measure | Train on recorded runs, then run the private benchmark again | Train on graded runs, then run the held-out set again | Runs are recorded; export and training handoff planned |
| Keep using it | Run the benchmark after each change to the model | The held-out set becomes the release check, run from the CLI before each deploy | Deploy check planned |

The business column is the [workflow-to-model package](workflow-to-model-package.md). No product found today joins these steps. Unsloth Studio covers local training without code, and Prime Intellect covers most of the loop for researchers from a CLI.

Generating practice tasks or training runs with a closed frontier model depends on that provider's terms. Anthropic's usage policy bars training a model on its inputs and outputs without prior authorization, and OpenAI and Google bar it for models that compete with theirs. Evaluation is not restricted, and an open-weight model avoids those terms. See Risks.

## Plugin packages

A plugin package is a git repository of agent skills. A user picks the packages they want, opens the coding CLI they already use under their own account, and the packages load there. The platform lists the packages and receives what they produce.

- **skill2env** turns an agent skill into Harbor tasks. Twelve pull requests are in review.
- **trace-to-skill** turns recorded trajectories into reusable skills, with source evidence and a human approval step. It works as a plugin today and is being made a package.
- **Harness building** is next: the agent writes a harness from the library's examples and the platform runs it against the others.
- **Workflow-to-model** is the [package for businesses](workflow-to-model-package.md): workflow search, a benchmark with a held-out set, training recipes and a deploy check.
- **Also planned:** task generation from a document corpus and fine-tuning routines for local models.

Harbor's September 2026 docs expose an MCP server for coding agents, so its own route to easier authoring is a coding agent that writes the task. Plugin packages take the same route and add a browser for inspecting and running what the agent wrote.

## Where it sits

| | Harbor and Harbor Hub | Prime Intellect | HUD DataVendor | General Environments |
|---|---|---|---|---|
| Write a task in the browser | No | No | No | Yes |
| Open, fork and edit single tasks from published benchmarks | No fork control found | No fork control found | No | Yes |
| Run in the browser | Yes; hosted runs need an access request | Yes, for environments the user can write to | Not offered | Yes |
| Subscriptions and local models | One subscription token documented; local models not documented | Any OpenAI-compatible endpoint; no subscription route documented | Not offered | Yes, both |
| Build and compare harnesses | Custom agents written in code | Five built-in harnesses | Not offered | Comparison built; agentic building planned |
| Training | Hands rollouts to other trainers | Full loop on its own compute | Not offered | Planned handoff |
| Paid tasks and buyer requests | None | Bounties from Prime Intellect | Yes: listings and buyer briefs, vendors reviewed and under NDA | Planned |
| Audience | Benchmark authors, agent builders, labs | Researchers, startups, enterprises training models | Vendor organisations and lab buyers | Newcomers first, then builders, labs and enterprises |

**Harbor** owns the format and runtime General Environments depends on. Its registry is for distributing tasks, by its own description, which leaves authoring open. It has also shipped hosted, browser-launched runs, so running in a browser is no longer a difference on its own.

**Prime Intellect** owns the training side. Its `verifiers` library loads Harbor datasets by registry name, so a task written in General Environments can already be used on its training stack.

**HUD DataVendor** is a live, gated marketplace. Vendors list environments and tasksets, buyers post briefs and receive priced offers, and delivery runs on Harbor or HUD infrastructure. Vendors are reviewed organisations under NDA and the catalogue is private.

**Kaggle Community Benchmarks** is the nearest community: tasks are written in a Python notebook in the browser, with free model quota, and they test a model with tools instead of an agent harness in a container. OpenAI's no-code Evals platform shuts down on 30 November 2026.

None of them is the place where a person who has never written a task learns to write one, builds it in a browser, proves it with real runs, and then takes it to any of the others. That is the position General Environments takes.

## Market

- Labs pay third parties several billion dollars a year for human and expert data. Reported gross run rates include Mercor at $2B (June 2026), Handshake at about $1B (April 2026) and Surge at $1.2B (2024).
- Reported prices are $200 to $2,000 per task and about $20,000 for a website replica. Exclusive rights sell at four to five times the non-exclusive price.
- Nearly all of that passes through closed, managed pipelines. Open contribution is unpaid or bounty-paid.
- Directories count between 38 and more than 80 environment vendors. Most are small and sell to one to three labs.

The research note gives the source and date for each figure and the full Kotler analysis.

## Plan

**Stage 1: community.** Open access beyond invites. Public sharing of forks and custom benchmarks. Shared-cost runs. Result export. The first plugin packages, starting with harness building. The measure is how many people run, fork and author, and how many authored tasks pass the validity gate.

**Stage 2: build and train.** The workflow-to-model package: workflow search, a benchmark with a held-out set, task-generation packages, trajectory export in training formats, a handoff to training on the user's own hardware or a hosted trainer, a second evaluation, and a deploy check. This closes the loop in both examples above.

**Stage 3: market.** Builders list tasks with a teaser and keep the full task private. Labs post requests for tasks of a stated type and volume. Enterprises commission evaluations from community builders. Run evidence from the platform (which tasks separate models, which graders agree with human grading) backs each listing. The platform keeps a share of each sale.

**Stage 4: more modalities.** Robotics, video and audio tasks in the same format.

## How it makes money

- **Now:** users pay for their own model calls with their own credentials. The platform meters the compute a run uses.
- **Stage 2:** the workflow-to-model package, sold to businesses. Its price and form are undecided.
- **Stage 3:** a share of task sales, filled requests and commissioned evaluations.
- **Later:** private evaluation runs for labs on held-out tasks, curated task sets chosen from run data, and a paid tier for components and harnesses.

No revenue forecast is given here. None of these lines has paying customers yet.

## Risks

| Risk | What the plan does about it |
|---|---|
| Harbor adds a task editor or prices hosted runs for individuals | Stay a clean layer over Harbor tasks, publish what the community builds in Harbor's format, and compete on learning and authoring |
| Labs pay most for tasks nobody has seen, and an open community makes tasks public | Authored tasks are private by default today. Stage 3 keeps a private track with teasers beside the open library |
| Review capacity limits supply. Terminal-Bench 2.0 kept 89 of 229 submitted tasks | The validity gate and the calibration views do part of a reviewer's work before a human looks |
| A gated marketplace already serves labs | Lead with the community. Tasks are in the format that marketplace delivers, so it can be a sales channel before it is a rival |
| Provider terms restrict training a model on frontier-model outputs | Build the training handoff around open-weight teacher models and the user's own data, and show each provider's terms at export |
| Subscription sign-in in a hosted platform has written conditions from Anthropic, and Google calls third-party use of Gemini CLI sign-in a violation | Keep API keys and local models as the base path, hold each subscription route to the provider's written conditions, and take legal review before public launch |
| Training on purchased books is unsettled law: district rulings were narrow and a September 2026 appeals ruling went against fair use | The platform hosts tasks and runs evaluations. A user's training data stays with the user, and the platform does not ingest books |
| Demand from enterprises for community-built evaluations is unproven | Stage 3 starts with lab requests and task sales, where prices and buyers are documented |
| The platform is a development deployment, invite-only | Stage 1 begins with opening access |

## Open decisions

1. **HUD DataVendor:** sell through it, compete with it, or both at different stages.
2. **Harbor Hub:** whether tasks built here publish to the Hub by default.
3. **Openness:** which parts are open source. One option opens the component registry and the benchmarks and keeps the market machinery closed.
4. **Compute pricing** for Stage 1, and whether shared-cost runs carry a fee.
5. **Workflow-to-model package:** its price and form, and whether training runs with a partner.
6. **Training step:** which teacher models the handoff supports, given provider terms, and whether to seek Anthropic's authorization for training on outputs.
