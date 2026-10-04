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
  at: "2026-10-04T15:26:18Z"
  method: "Product status rows read on the development deployment on 2026-10-04 (benchmark library, My tasks, Agents and harnesses, Runs, Registry, Settings pages) and against README.md, okf/datasets/custom-benchmarks.md and the open pull requests 678 to 689. Campaigns, export and post-training were searched for in web/src and services/api/src and not found, so they are listed as planned. Market and competitor statements are carried from okf/research/market-landscape-2026-10.md, which records each source and which claims were re-read on the live page. The staged plan, the business model and the open decisions are the owner's direction and proposals, not verified facts."
  status: pass
stale_after: "2027-01-04T00:00:00Z"
related:
  - "okf/research/market-landscape-2026-10.md"
  - "okf/datasets/custom-benchmarks.md"
  - "okf/datasets/benchmark-suites.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/datasets/harbor-task-shape.md"
depends_on: []
implements: []
supersedes: []
---

# General Environments: Vision and Plan

Version 1, 4 October 2026. Product status was checked on the development deployment on that date. Market figures and their sources are in the [market landscape note](../research/market-landscape-2026-10.md).

## Summary

General Environments is a browser-first community platform for agent evaluation. Anyone can open a published benchmark, read any task inside it, run a model on it with keys they already hold, fork it, and build a task of their own without a command line. It is built on [Harbor](https://github.com/harbor-framework/harbor), the open-source evaluation framework, so every task is a standard Harbor task.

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
- **Run.** Pick tasks, harnesses and models, and run them on isolated machines. Model calls use the user's own API keys or subscriptions, or a model served from their own hardware.
- **Build.** Fork a task or a whole benchmark into a private benchmark, edit it, or write a new task in the workbench. A validity gate checks that a task is solvable and is not passed by doing nothing.
- **Compare.** Trajectories, per-criterion grades, failure-mode views and leaderboards show what a run did and how models differ on a task.

Harbor owns execution and grading. General Environments owns the browser product around it: the library, authoring, credentials, hosted execution, diagnostics and, later, the market.

## What exists today

| Capability | State on 4 October 2026 | Status |
|---|---|---|
| Benchmark library | 222 published benchmarks, each split into tasks with domain and capability labels, run history and a leaderboard | Built |
| Harness library | 67 agent harnesses listed (Harbor built-ins and benchmark authors' own agents), each with an integration status | Built |
| Runs | One task or a benchmark selection against several harnesses, models and judges; 3,371 runs recorded | Built |
| Model access | Own API keys and OAuth subscriptions in a vault; a budgeted gateway with one key per job | Built |
| Local models | LM Studio, Ollama, vLLM or a LiteLLM proxy on the user's hardware, joined through a platform relay | Built |
| Execution | Local Docker and isolated cloud machines | Built |
| Fork and extend | Fork tasks or a whole benchmark into a private custom benchmark, edit, save versions, run | Built |
| Authoring workbench | Draft, validate, run the validity gate, submit for review | Built |
| Diagnostics | Live trajectories, per-criterion grades, failure modes, hint ladder, fork comparison | Built |
| Skill to task (skill2env) | Turn an existing agent skill into private Harbor tasks | In review |
| Component registry | One publishing flow for apps, reward functions, harnesses and interface modules | Preview |
| Public sharing of custom benchmarks | Custom benchmarks are private to their owner | Planned |
| Shared-cost runs, result export, training handoff | Named on the public coming-soon page; not built | Planned |
| Access | Invite-only; sign-in is wired and production authorization is still gated | In progress |

## One example, end to end

A hobbyist wants a local model that is good at home repair.

| Step | What they do | Status |
|---|---|---|
| 1 | Fork the `mercor/ace-diy` benchmark into a private benchmark and add tasks drawn from the repairs they plan to do | Built |
| 2 | Keep those tasks private so they stay a clean test | Built |
| 3 | Buy DIY books, convert them to text, and continue pretraining an open model on their own hardware | Outside the platform; planned as a plugin package |
| 4 | Use a frontier model and a task-generation plugin to turn the books into about 2,000 practice tasks | Planned; skill2env is the first package of this kind |
| 5 | Run frontier models on the practice tasks, then the local model through the relay | Built |
| 6 | Train the local model on the recorded runs, then run the private benchmark again to measure the change | Runs are recorded; export and training handoff are planned |

No product found today joins these steps for a hobbyist. Unsloth Studio covers local training without code, and Prime Intellect covers most of the loop for researchers from a CLI.

Steps 4 and 6 depend on model providers' terms. Anthropic's usage policy bars training a model on its inputs and outputs without prior authorization, and OpenAI and Google bar it for models that compete with theirs. Evaluation is not restricted, and an open-weight teacher model avoids those terms. See Risks.

## Plugin packages

A plugin package is a git repository of agent skills. A user picks the packages they want, opens the coding CLI they already use under their own account, and the packages load there. The platform lists the packages and receives what they produce.

- **skill2env** turns an agent skill into Harbor tasks. Twelve pull requests are in review.
- **trace-to-skill** turns recorded trajectories into reusable skills, with source evidence and a human approval step. It works as a plugin today and is being made a package.
- **Planned:** task generation from a document corpus, fine-tuning routines for local models, and harness benchmarking.

Harbor's September 2026 docs expose an MCP server for coding agents, so its own route to easier authoring is a coding agent that writes the task. Plugin packages take the same route and add a browser for inspecting and running what the agent wrote.

## Where it sits

| | Harbor and Harbor Hub | Prime Intellect | HUD DataVendor | General Environments |
|---|---|---|---|---|
| Write a task in the browser | No | No | No | Yes |
| Open, fork and edit single tasks from published benchmarks | No fork control found | No fork control found | No | Yes |
| Run in the browser | Yes; hosted runs need an access request | Yes, for environments the user can write to | Not offered | Yes |
| Subscriptions and local models | One subscription token documented; local models not documented | Any OpenAI-compatible endpoint | Not offered | Yes, both |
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

**Stage 1: community.** Open access beyond invites. Public sharing of forks and custom benchmarks. Shared-cost runs. Result export. The first plugin packages. The measure is how many people run, fork and author, and how many authored tasks pass the validity gate.

**Stage 2: build and train.** Task-generation packages, trajectory export in training formats, and a handoff to training on the user's own hardware or a hosted trainer, followed by a second evaluation. This closes the loop in the example above.

**Stage 3: market.** Builders list tasks with a teaser and keep the full task private. Labs post requests for tasks of a stated type and volume. Enterprises commission evaluations from community builders. Run evidence from the platform (which tasks separate models, which graders agree with human grading) backs each listing. The platform keeps a share of each sale.

**Stage 4: more modalities.** Robotics, video and audio tasks in the same format.

## How it makes money

- **Now:** users pay for their own model calls with their own credentials. The platform meters the compute a run uses.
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
5. **First packages after skill2env:** task generation or the local fine-tuning routine.
6. **Training step:** which teacher models the handoff supports, given provider terms, and whether to seek Anthropic's authorization for training on outputs.
