---
type: concept
title: "Standard Environments: Vision and Plan"
description: "What Standard Environments is for, what is built, how it sits beside Harbor and Prime Intellect, and the staged plan from a community platform to a market for agent tasks."
tags:
  - concept
  - strategy
  - vision
  - roadmap
  - positioning
timestamp: "2026-10-05T22:38:43Z"
status: draft
sources: []
verified:
  by: "codex/landing-business-teaser"
  at: "2026-10-08T21:21:47Z"
  method: "Public teaser section (2026-10-08): read against landing/public/index.html and landing/README.md. The service descriptions are the owner's direction, not verified application features. This source-only check does not reverify earlier deployment or market claims. Earlier: AWS lanes retired (2026-10-05): the Execution row and the compute paragraph no longer say an AWS lane awaits acceptance; read against ge_core/lanes.py (docker, gke, gcpbatch) and the two tombstones. Earlier: Product status rows read on the development deployment on 2026-10-04 (benchmark library, My tasks, Agents and harnesses, Runs, Registry, Settings pages) and against README.md, okf/datasets/custom-benchmarks.md and the open pull requests 678 to 689. Campaigns, export and post-training were searched for in web/src and services/api/src and not found, so they are listed as planned. Market and competitor statements are carried from okf/research/market-landscape-2026-10.md, which records each source and which claims were re-read on the live page. The staged plan, the business model and the open decisions are the owner's direction and proposals, not verified facts. Revision of 2026-10-04: the opening follows the copy read on standardenvs.com that day; the providers named as working today (Codex, Antigravity, OpenAI, DeepSeek) are the owner's statement, and the refused Gemini subscription pair was read in packages/ge-core/src/ge_core/models/credential.py; the two-to-four launch comparison and pinned harness releases were read in okf/architectures/run-submission.md and okf/architectures/harness-release-catalog.md; harness building, workflow search, the held-out split and the deploy check were not found in the code and are listed as planned. Revision 3 of 2026-10-04: the Decisions section, the compute margin and its illustration, the openness statement and the sandbox list are the owner's answers and statements that day; the list's 4 local and 26 remote entries match the counts the research session read in Harbor's sandbox docs. The trace-to-skill description was read from that plugin's README and its ingest, induce, evaluate, review, export and skill2env skill files in the owner's plugins repository. Revision 4 of 2026-10-04: run durations and the list-price cost per run are carried from okf/research/sandbox-pricing-2026-10.md, which records how they were computed; the cloud bill of about $300 is the owner's own figure and was not read from a billing export; the Hugging Face limits are carried from the same pricing note; HUD DataVendor was taken out of this note at the owner's request and stays in the market landscape note; enterprise evaluations as the plan's second part, and the expectation that it is the larger opportunity, are the owner's of 2026-10-04, and the research found no size for that segment; the builder profile and portfolio, placed in Stage 1 so Stages 2 and 3 can rely on it, are the owner's stated intent of 2026-10-04, not built; Unsloth's own docs page was read on 2026-10-04 for 'run and train AI models on your own local hardware'; the ge CLI commands (task init, task validate, run, grade) were read in cli/src/ge_cli/main.py and no publish command was found; the stored-token, CLI and training-data decisions are the owner's; Anthropic's 'owns its Outputs' sentence and the usage-policy line on training were re-read on the live commercial terms and usage policy pages on 2026-10-04. Revisions after 17:30Z on 2026-10-04, up to 18:59Z, answered review findings on pull request 697: one judge per launch was read in RunGroupLaunchRequest in services/api/src/ge_api/schemas.py, the three parts of a task in okf/datasets/harbor-task-shape.md, and the roster's supported combinations in okf/architectures/harbor-harness-matrix.md; the Thomson Reuters v. Ross wording is carried from the market landscape note and the cost wording from the sandbox pricing note. The status rows were not re-read on the deployment after 17:30Z."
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
  - "okf/research/sandbox-pricing-2026-10.md"
  - "okf/architectures/harness-release-catalog.md"
  - "okf/architectures/run-submission.md"
depends_on: []
implements: []
supersedes: []
---

# Standard Environments: Vision and Plan

Version 9, 4 October 2026. Product status was checked on the development deployment on that date. Market figures and their sources are in the [market landscape note](../research/market-landscape-2026-10.md).

## Summary

Standard Environments is a place to build and run agent evaluations within a community. Access is invite-only today, and opening it is the first step of the plan. Anyone can look inside a published task to see how it was made, fork it, fix it, or build a benchmark for their own use case, in a browser. They run any supported model and harness combination on any task with the subscriptions and API keys they already have, or with a local model on their own machine, and they can compare harnesses side by side. Building a harness of their own with a coding agent is planned. It is built on [Harbor](https://github.com/harbor-framework/harbor), the open-source evaluation framework, so every task is a standard Harbor task.

The plan has three parts. The first is a community where people learn agent evaluation by doing it, and where a well-built task is something a non-researcher can produce. The second is evaluation and model training for enterprises: a business gets a private benchmark for one of its own workflows and a model trained and checked against it, built by its own team or commissioned from the community's builders. The third follows only if the first works. Once the platform is established and its community produces tasks that labs want, it can add a market where tasks are requested and sold, and keep a small share of each sale.

The same task format later extends from text and code to robotics, video and audio.

## Landing redesign — 28 October 2026

The landing page leads with "Evaluate and refine agentic workflows for any business outcome", in a light theme by default. A hero diagram shows one set of tasks running on every harness and the models each drives, with score, spread and cost coming back and the refinement returning as a pull request. Below it sit three dated counts (open benchmarks, tasks, harnesses), a problem statement, four steps (create, run, explore, refine) beside a loop diagram, the own-keys and `se.toml` notes, and an early-access form, folded behind a Request early access button, that posts to the contact endpoint under the access request type. An About page describes the company. Campaigns, composing a benchmark from the library and self-starting reruns appear on the page marked Next; none of the three is in the application yet.

## Public teaser iteration — 8 October 2026

The landing page then presented community participation and bespoke services as two paths into a shared evaluation, analysis and improvement loop. It retains Coming soon status and developer sign-in; it adds no signup, sales form or application controls. Community copy includes forking tasks or entire benchmarks and creating custom benchmarks. The service copy welcomes individuals, teams and businesses, with custom workflows and harnesses, expert evaluation design, and ongoing testing with review of proposed case updates.

These service descriptions are the owner's offering direction, not evidence that automated triggers, case-update review or autonomous improvement have shipped in the application. The teaser does not establish application feature availability; production delivery follows the landing deployment workflow.

## The gap

- **Evaluation tooling is written for researchers.** Of eighteen open and community platforms checked, none lets a non-researcher author an agentic task in a browser. Harbor's registry announcement says "We don't anticipate that task development itself happens in the registry". Prime Intellect's site describes "One CLI loop: init, develop, eval, push".
- **Benchmarks arrive as whole corpora.** A newcomer who wants to learn how a good task is built has no place to open one, see its parts, change it and run it again.
- **Capable builders have no route in.** A domain expert or engineer who could write hard, checkable tasks can today only do so as a contractor inside a data vendor's closed pipeline.
- **Paid supply is closed.** Labs buy tasks through managed vendors and gated marketplaces. The open side of the field is unpaid or paid by small bounties from a single sponsor.

## What Standard Environments is

A task has three parts: an environment, a goal, and verifiers that check what the agent did. A harness, the program the agent runs in, is picked when the task is run. The platform makes the task visible and editable in a browser, and shows the harness each run used.

- **Learn.** Every published benchmark is split into its tasks. Each task opens to show its instruction, environment, grading criteria and every run recorded against it.
- **Run.** Pick tasks, harnesses and models, and run them on isolated machines. Model calls use the user's own subscription through the vendor's CLI, an API key from a model or inference provider, or a model served from their own hardware.
- **Build.** Fork a task or a whole benchmark into a private benchmark, edit it, or write a new task in the workbench. People who prefer a terminal can build a task locally with the CLI. A validity gate checks that a task is solvable and is not passed by doing nothing.
- **Experiment with harnesses.** Run the same tasks under different harnesses and harness versions side by side. Building a custom harness with the user's own coding CLI is planned.
- **Compare.** Trajectories, per-criterion grades, failure-mode views and leaderboards show what a run did and how models differ on a task.

Harbor owns execution and grading. Standard Environments owns the browser product around it: the library, authoring, credentials, hosting for Harbor runs, diagnostics and, later, the market.

## What exists today

| Capability | State on 4 October 2026 | Status |
|---|---|---|
| Benchmark library | 222 published benchmarks, each split into tasks with domain and capability labels, run history and a leaderboard | Built |
| Harness library | 67 agent harnesses listed (Harbor built-ins and benchmark authors' own agents), each with an integration status | Built |
| Runs | One task or a benchmark selection against several harnesses and models, with one judge per launch; 3,371 runs recorded | Built |
| Model access | Subscriptions through the vendor's own CLI (Codex and Antigravity today) and API keys (OpenAI and DeepSeek today), held in a vault; a budgeted gateway with one key per job | Built; more providers being added |
| Local models | LM Studio, Ollama, vLLM or a LiteLLM proxy on the user's hardware, joined through a platform relay | Built |
| Execution | Local Docker and isolated cloud machines on GCP. Two AWS lanes were built and retired (2026-10-02 and 2026-10-05); none exists now | Built on GCP |
| Fork and extend | Fork tasks or a whole benchmark into a private custom benchmark, edit, save versions, run | Built |
| Authoring workbench | Draft, validate, run the validity gate, submit for review | Built |
| Command-line tool | The `se` CLI creates, validates, runs and grades a task on the user's own machine | Built |
| Harness comparison | Two to four launches side by side on the same tasks, with a pinned release per harness CLI | Built |
| Diagnostics | Live trajectories, per-criterion grades, failure modes, hint ladder, fork comparison | Built |
| Skill to task (skill2env) | Turn an existing agent skill into private Harbor tasks | In review |
| Custom harness building | Build a harness with the user's own coding CLI from the library's examples, then run it beside the others | Planned |
| Workflow search | Describe a workflow and get a benchmark assembled from matching tasks | Planned |
| Bring your own sandbox | Enter a key for one of the remote sandbox providers Harbor supports and run there | Planned |
| Publish to Harbor Hub | An option per task, for tasks the user has run; off by default | Planned |
| Publish from the CLI | Send a task built locally to the platform or to Harbor Hub | Planned |
| Component registry | One publishing flow for apps, reward functions, harnesses and interface modules | Not planned; its preview page was removed on 2026-11-13 |
| Public sharing of custom benchmarks | Custom benchmarks are private to their owner | Planned |
| Shared-cost runs, result export, training handoff | Named on the public coming-soon page; not built | Planned |
| Access | Invite-only; sign-in is wired and production authorization is still gated | In progress |

## Model access

Model calls are paid with the user's own credentials. There are three routes.

- **Subscriptions.** A subscription the user already pays for runs through that vendor's own CLI as the harness. Codex with a ChatGPT subscription and Antigravity work today. Such a run has no per-token bill, and the subscription's own usage limits apply.
- **API keys and inference providers.** OpenAI and DeepSeek keys work today. Other model and inference providers are being added.
- **Local models.** A model served from the user's own hardware joins through the relay, with no model cost.

Evaluation runs use many tokens, and where a provider offers both, a subscription usually costs less than per-token billing. Harbor documents one subscription token and Prime Intellect documents none.

Each subscription runs only through the vendor's own unmodified CLI. For Claude Code, Anthropic's terms describe this case: a product may run the unmodified Claude Code in hosted sandboxes when each user signs in with their own plan and that usage is billed to the user. A provider's subscription route is offered only after its terms and its technical route are confirmed. Google subscriptions run through Antigravity. A Gemini CLI subscription is not offered until its terms have been researched.

## Compute and sandboxes

Runs execute today on local Docker and on the platform's cloud machines on GCP. Two AWS lanes were built and retired in October 2026 ([AWS Batch](../architectures/aws-batch.md), [EC2](../architectures/aws-ec2-lane.md)), and their AWS resources are destroyed; no lane outside GCP exists now. The plan is to bill that compute at cloud cost plus a margin. No payment processor is connected yet, so nothing is billed today, and the rate is not set.

The cost is small. The platform's 2,335 successful agent runs took a median of 16.8 minutes from start to finish, and nine in ten finished within 27 minutes. At Google's list price the median run costs about $0.06 on the platform's default machine (n2-standard-4: 4 vCPU, 16 GiB). Counting the 1,020 failed and cancelled runs as well, all recorded run time comes to about $215, or about $0.09 per successful run. These are estimates. They run high because the recorded time includes waiting for machines to start, and they price every run on the default machine, so a run that asked for a larger machine or a GPU cost more. Billing a run at twice that would come to about $0.18. The owner's whole cloud bill for the period was about $300, which also covers the database and storage.

Those runs are mostly short tasks: 1,394 of the 2,335 come from the apex-agents benchmarks. The library also holds tasks that run for many hours, and the longest recorded run took 19.9 hours. At list price a 20-hour run costs about $4 on the platform's machine and about $9 at Daytona's rate, so the choice of compute matters most on long tasks.

Bringing your own sandbox is planned. It is one more thing a user can supply themselves, after model credentials and a local model. A user enters their own key for a sandbox provider and runs there, onboarded the way Harbor onboards them.

Hosted sandboxes cost more than plain cloud machines. For the same reserved CPU and memory, the providers with public prices list at 1.4 to 4.7 times the Google machine the platform runs, and at 2 to 7 times Google's cheapest machine type. At list price for machine time alone, the platform's median run would cost $0.13 on Daytona, $0.19 on Modal and $0.23 on Runloop, against $0.06 on the platform's machine. So this route suits users who already pay for a sandbox, and the platform's own machines stay the low-cost default for most tasks.

Hugging Face's sandboxes are the one cheaper exception, at $0.01 to $0.03 an hour: under $0.01 for a median run and $0.20 to $0.60 for a 20-hour run. They are experimental, and Harbor's adapter for them runs a single container from a prebuilt public image, without Docker Compose and without cutting off internet access. They are the first sandbox provider to onboard, for the tasks that fit those limits.

GPU tasks are a separate case, and many of the long-running and machine-learning tasks need one. The platform's Google machines run T4 and L4 GPUs today. Hugging Face's GPU prices are close to Google's for those two ($0.40 against $0.54 an hour for a T4, $0.80 against $0.85 for an L4) and lower for larger GPUs. Harbor's Hugging Face adapter does not yet accept a task that asks for a GPU, so that route needs a patch. Harbor's GPU-capable sandboxes today are daytona, modal, gke, beam, opensandbox and prime. The [pricing note](../research/sandbox-pricing-2026-10.md) has every figure and source.

Harbor's supported targets are the list to onboard:

- **Local runtimes:** docker (the default), podman, apple-container, singularity.
- **Remote sandboxes:** ack, beam, blaxel, cua-cloud, cwsandbox, daytona, e2b, ec2, gke, hf-sandbox, hyperbrowser, islo, langsmith, modal, novita, opensandbox, openshift, runloop, skypilot, tensorlake, use-computer, vercel, runta, prime, mosaic, smol.

## Harness building and experimentation

A harness is the program that drives a model through a task: its loop, tools, prompts and context handling. A score depends on the harness as well as the model, so the harness is worth testing in its own right.

- **Today.** The library lists 67 harnesses with their source and integration notes. A run can pin a release of a harness CLI, and a comparison runs two to four configurations side by side on the same tasks.
- **Planned.** A harness-building package. The user opens their own coding CLI, loads the package, and has the agent write or modify a harness using the library's harnesses as examples. The platform runs the new harness on chosen tasks beside the existing ones, and the user repeats until it scores better. Finished harnesses publish through the component registry.

It follows trace-to-skill in the order of work.

## Two examples

A hobbyist wants a local model that is good at home repair. An accounting firm wants an open model, run on its own servers, to prepare month-end reconciliations.

| Step | Hobbyist | Business | Status |
|---|---|---|---|
| Assemble a benchmark | Fork `mercor/ace-diy` and add tasks from planned repairs | Describe the workflow; search gathers matching tasks, such as those in `apex-accounting`, into a private benchmark | Forking and private benchmarks built; workflow search planned |
| Split train and test | Split the private benchmark once; the test part is never trained on | Split the private benchmark once; the test part is the evaluation set | Private benchmarks built; split planned |
| Baseline | Run frontier models and the local model | Pick among candidate open models on a validation part, then baseline the chosen one on the test part | Runs built; split planned |
| Teach the domain | Continue pretraining on purchased DIY books | Continue pretraining on internal documents and data | Runs on the user's hardware; recipe planned as a package |
| Add training tasks | Generate about 2,000 tasks from the books | Generate tasks from internal documents and from the firm's own agent traces | Planned package |
| Post-train and measure | Train on runs of the training tasks, then run the test set again | Train on graded runs of the training tasks, then run the test set again | Runs are recorded; export and training handoff planned |
| Keep using it | Run the test part before keeping a new version of the model | The test set becomes the release check, run from the CLI before each deploy | Deploy check planned |

The business column is the [workflow-to-model package](workflow-to-model-package.md). No product found today joins these steps. Unsloth trains and runs models on the user's own hardware and is the planned route for on-device training. Prime Intellect covers most of the loop for researchers from a CLI.

Generating practice tasks or training runs with a closed frontier model depends on that provider's terms. Anthropic's usage policy bars training a model on its inputs and outputs without prior authorization. OpenAI and the Gemini API bar it for models that compete with theirs. Google's general terms, which cover its subscriptions, bar using AI-generated content to develop machine-learning models, with no such qualifier. Evaluation is not restricted, and an open-weight model avoids those terms. See Risks.

## Plugin packages

A plugin package is a git repository of agent skills. A user picks the packages they want, opens the coding CLI they already use under their own account, and the packages load there. The platform lists the packages and receives what they produce.

- **trace-to-skill** is next. It takes a user's own agent traces from Codex, Claude Code or Harbor and converts them to Harbor's trajectory format with Harbor's own converters. The user's agent then proposes a reusable skill in which every step cites the trace events behind it. The skill is tested in paired trials, with and without it, against a rubric fixed beforehand, and a person approves or rejects it. It works as a plugin today.
- **skill2env** takes an approved skill and builds a Harbor task around it, with its environment and artifacts. Twelve pull requests are in review.
- **Harness building** follows: the agent writes a harness from the library's examples and the platform runs it against the others.
- **Workflow-to-model** is the [package for businesses](workflow-to-model-package.md): workflow search, a benchmark with a held-out set, training recipes and a deploy check.
- **Also planned:** task generation from a document corpus and fine-tuning routines for local models.

The first two form one pipeline: traces become a tested skill, and the skill becomes a task. The result is a custom task for one specific use case, built from work the user has already done.

Harbor's September 2026 docs expose an MCP server for coding agents, so its own route to easier authoring is a coding agent that writes the task. Plugin packages take the same route and add a browser for inspecting and running what the agent wrote.

## Where it sits

| | Harbor and Harbor Hub | Prime Intellect | Standard Environments |
|---|---|---|---|
| Write a task in the browser | No | No | Yes |
| Open, fork and edit single tasks from published benchmarks | No fork control found | No fork control found | Yes |
| Run in the browser | Yes; hosted runs need an access request | Yes, for environments the user can write to | Yes |
| Subscriptions and local models | One subscription token documented; local models not documented | Any OpenAI-compatible endpoint; no subscription route documented | Yes, both |
| Build and compare harnesses | Custom agents written in code | Five built-in harnesses | Comparison built; agentic building planned |
| Training | Hands rollouts to other trainers | Full loop on its own compute | Planned: on-device training with Unsloth, which also runs the model locally |
| Paid tasks and buyer requests | None | Bounties from Prime Intellect | Planned: labs post requests for quotes and builders bid, as on a freelance marketplace |
| Audience | Benchmark authors, agent builders, labs | Researchers, startups, enterprises training models | Anyone building or running evaluations: newcomers, builders, labs and enterprises |

**Harbor** owns the format and runtime Standard Environments depends on. Its registry is for distributing tasks, by its own description, which leaves authoring open. It has also shipped hosted, browser-launched runs, so running in a browser is no longer a difference on its own. Standard Environments treats Harbor as its base and aims at a broader group than Harbor's benchmark authors and labs, with more built around the task: learning, forking, model access, comparison and training.

**Prime Intellect** owns the training side. Its `verifiers` library loads Harbor datasets by registry name, so a task written in Standard Environments can already be used on its training stack.

**Kaggle Community Benchmarks** is the nearest community: tasks are written in a Python notebook in the browser, with free model quota, and they test a model with tools instead of an agent harness in a container. OpenAI's no-code Evals platform shuts down on 30 November 2026.

None of them makes it easy for anyone, from a person who has never written a task to a lab team, to build a task in a browser, prove it with real runs, and keep it or share it. That is the position Standard Environments takes.

## Openness

Open means that everything on the platform is visible from end to end. A task's instruction, environment and verifiers, and the harness, runs and grades recorded against it, can all be inspected, and nothing is a black box. Tasks will often come from users' own repositories.

The core tools the platform uses are intended to be open source. Whether the whole platform is open-sourced, and how, is undecided.

## Market

- Labs pay third parties several billion dollars a year for human and expert data. Reported gross run rates include Mercor at $2B (June 2026), Handshake at about $1B (April 2026) and Surge at $1.2B (2024).
- Reported prices are $200 to $2,000 per task and about $20,000 for a website replica. Exclusive rights sell at four to five times the non-exclusive price.
- Nearly all of that passes through closed, managed pipelines. Open contribution is unpaid or bounty-paid.
- Directories count between 38 and more than 80 environment vendors. Most are small and sell to one to three labs.

Enterprises are a second group of buyers. They already pay for evaluation software (Braintrust, LangSmith, Arize, Galileo, Patronus) and for bespoke simulations built by vendors such as Veris, Collinear, Patronus and Turing. No place was found where a business commissions an evaluation from a community of builders, and no size for this segment was found. The owner expects bespoke model training and agentic evaluation for enterprises to be the larger opportunity, ahead of sales to labs.

The research note gives the source and date for each figure and the full Kotler analysis.

## Plan

**Stage 1: community.** Open access beyond invites. Public sharing of forks and custom benchmarks, with an option to publish a task the user has run to Harbor Hub. Shared-cost runs, delivered as campaigns: signed-in users split a public benchmark across their own credentials and the result goes on the leaderboard (`okf/architectures/campaigns.md`). Result export. Bring-your-own sandbox keys. The first plugin packages: trace-to-skill, then harness building. Each builder has a named profile and a public portfolio: the tasks they chose to publish and the run evidence behind them. Private benchmarks and work commissioned by a business stay out of a portfolio unless their owner publishes them. Confirming identity, for example through a linked LinkedIn profile, is being considered. The measure is how many people run, fork and author, and how many authored tasks pass the validity gate.

**Stage 2: enterprise evaluations and training.** A business gets a private benchmark for one of its own workflows and uses it to choose, train and re-check a model. It can build the benchmark itself with the workflow-to-model package, which comes first. Commissioning a benchmark from community builders follows once builders have portfolios from Stage 1 to show, and a business finds them through those portfolios. The package covers workflow search, a benchmark with a held-out set, task-generation packages, trajectory export in training formats, a handoff to training on the user's own hardware with Unsloth or on a hosted trainer, a second evaluation, and a deploy check. This closes the loop in both examples above, and the business example is this stage.

**Stage 3: a market for labs, if the opportunity is there.** This stage starts only after the platform is established. Builders list tasks with a teaser and keep the full task private. A lab can inspect a builder's portfolio before asking for a quote. Labs post requests for quotes for tasks of a stated type and volume, and builders respond with offers, as on a freelance marketplace such as Upwork. Run evidence from the platform (which tasks separate models, which graders agree with human grading) backs each listing. The platform keeps a share of each sale.

**Stage 4: more modalities.** Robotics, video and audio tasks in the same format.

## How it makes money

- **Now:** users pay for their own model calls with their own credentials. The platform bills nothing yet. The decided policy is to bill the compute a run uses at cloud cost plus a margin, and a run costs about $0.09 in compute.
- **Stage 2:** the workflow-to-model package, sold to businesses, and evaluations commissioned from community builders, with the platform keeping a share. Prices and form are undecided.
- **Stage 3:** if the opportunity works out, data and task sales to labs and filled requests for quotes, with the platform keeping a share.
- **Later:** private evaluation runs for labs on held-out tasks, curated task sets chosen from run data, and a paid tier for components and harnesses.

No revenue forecast is given here. None of these lines has paying customers yet.

## Risks

| Risk | What the plan does about it |
|---|---|
| Harbor adds a task editor or prices hosted runs for individuals | Stay a clean layer over Harbor tasks, let users publish their tasks to Harbor Hub, and compete on learning and authoring |
| Labs pay most for tasks nobody has seen, and an open community makes tasks public | Authored tasks are private by default today. Stage 3 keeps a private track with teasers beside the open library |
| Review capacity limits supply. Terminal-Bench 2.0 kept 89 of 229 submitted tasks | The validity gate and the calibration views do part of a reviewer's work before a human looks |
| Gated marketplaces already serve labs | The plan does not depend on selling tasks. Users build tasks for their own use, and selling to labs is considered only after the platform is established. When it is, the offer is different: named builders with open portfolios that a lab can judge by the work |
| Provider terms restrict training a model on frontier-model outputs. Anthropic's commercial terms say the customer "owns its Outputs", and its usage policy bars using outputs to train a model without its authorization | Result export, once built, hands a user their own runs and restricts nothing. How a user trains on their own outputs is the user's decision |
| Subscription terms differ by provider. Anthropic allows a hosted, unmodified Claude Code with each user's own plan, says products built on its Agent SDK should use API keys, and says developers may not store Claude.ai session tokens. Google's Gemini CLI terms bar reaching its service with other software through the CLI's sign-in, and do not address an individual running the real CLI on a hosted platform | Run subscriptions only through the vendor's own unmodified CLI, never through another client. Before adding Claude subscriptions, ask Anthropic how a sign-in token held in the vault is treated |
| Training on purchased books is unsettled law: district rulings on books were narrow, and in September 2026 the Third Circuit upheld a ruling against fair use in Thomson Reuters v. Ross, a case about legal headnotes used to train a competing product, not about books | The platform hosts tasks and runs evaluations and does not ingest books. With local training a user's training data stays on the user's machines; a hosted trainer would receive it under its own terms |
| Demand from enterprises for community-built evaluations is unproven | Stage 2 starts with the self-serve package, which a business can use without hiring anyone. Commissioning is added once builders have portfolios to show |
| The platform is a development deployment, invite-only | Stage 1 begins with opening access |

## Decisions

Made on 4 October 2026:

- **Harbor Hub:** publishing is an option per task, for tasks the user has run, and is off by default.
- **Compute:** to be billed at cloud cost plus a margin, with bring-your-own sandbox keys as an alternative. Cloud runs stay on standard machines, not Spot. Hugging Face is the first sandbox provider to onboard.
- **Package order:** trace-to-skill follows skill2env, then harness building.
- **Stored sign-in tokens:** kept for now, while the owner is the only user. The question to Anthropic is settled before public launch, and stored tokens are purged then if required.
- **Local creation:** a CLI route stays beside the browser, with publishing from it to the platform or Harbor Hub.
- **Enterprise evaluations:** a part of the plan in its own right, at Stage 2, ahead of the market for labs.
- **Training data:** a user's runs are the user's data. Result export is planned. Once built, it will hand a user every run they made, and the platform will place no restriction on training with them.

Still open:

1. **Open source:** whether the whole platform is opened or only its core tools, and how.
2. **Compute margin:** the rate, and whether shared-cost runs carry a fee.
3. **Workflow-to-model package:** its price and form, and whether training runs with a partner.
