---
type: research
title: "Research: Market Landscape for Agent Tasks and Evaluation (October 2026)"
description: "Who builds, hosts and sells agent tasks and environments as of 2026-10-04, what labs pay, the provider terms and court rulings the plan depends on, and a Kotler PESTEL and SWOT for General Environments."
tags:
  - research
  - market
  - competitors
  - pestel
  - swot
  - legal
timestamp: "2026-10-04T15:55:00Z"
status: draft
sources: []
verified:
  by: "claude-opus-5-5"
  at: "2026-10-04T15:55:00Z"
  method: "Three Opus 5.5 research sessions fetched every cited page on 2026-10-04 and tagged each claim as page-read, snippet-only or unverified; their full reports with every URL are in the owner's notes under scratch/2026-10-04-vision-market. The writer then re-read these claims on the live pages the same day: Harbor's registry statement on task development, the Hosted Harbor access form, the Harbor viewer's New run control, Harbor's MCP for coding agents, Prime Intellect's 'One CLI loop' and 2,500+ environments, the verifiers HarborTaskset page, the shared LoRA end date, Prime Intellect's statement on closed environment vendors, DataVendor's briefs and supply-types pages, Anthropic's usage policy clause on training, the Claude Code credential and hosting conditions (re-read in full after the owner questioned the first reading), the Gemini CLI sentence on third-party software (read from the raw file), the Gemini API compete clause and the OpenAI Evals shutdown notice. DataVendor's 20 percent share was read by the research session and could not be re-read by the writer. Revenue, valuation and price figures are press reports or company claims as labelled, not audited."
  status: pass
stale_after: "2027-01-04T00:00:00Z"
related:
  - "okf/strategy/vision-plan.md"
  - "okf/architectures/auth-byok-run-security-spec.md"
  - "okf/architectures/harbor-fork-chain.md"
  - "okf/research/sandbox-providers-and-byok.md"
  - "okf/adrs/adr-0008-platform-owned-subscription-refresh.md"
depends_on: []
implements: []
supersedes: []
---

# Research: Market Landscape for Agent Tasks and Evaluation (October 2026)

This note supports the [vision and plan](../strategy/vision-plan.md). Everything here was fetched on 2026-10-04. It reports what sources say and is not legal or financial advice.

Labels on figures: **reported** means press citing documents or sources, **company claim** means the company's own statement, **snippet** means seen only in a search result and not opened.

## Findings in brief

1. **No platform lets a non-researcher author an agentic task in a browser.** Eighteen open and community platforms were checked. Every one that supports environment-plus-verifier tasks authors them in code or files.
2. **"Both are CLI-first" is now only half true.** Harbor Hub has a browser job launcher, browsable trajectories and hosted leaderboards. Authoring is still files and a CLI on Harbor and on Prime Intellect.
3. **A marketplace for tasks already exists in gated form.** HUD's DataVendor has vendor listings, buyer-posted briefs with priced offers, and delivery on Harbor or HUD infrastructure. Vendors are reviewed organisations under NDA and the catalogue is private.
4. **Spending is large and goes through closed pipelines.** Reported vendor run rates sum to roughly $5B a year across seven vendors, almost all through managed pipelines. Open contribution is unpaid or bounty-paid by one sponsor.
5. **No product joins benchmark, task generation, trajectories, local fine-tuning and re-benchmark for a hobbyist.** The parts exist separately.
6. **Provider terms restrict the training step in the hobbyist example.** Anthropic's usage policy bars training a model on inputs and outputs without prior authorization. OpenAI and the Gemini API bar it for models that "compete". Google's general terms, which cover its subscriptions, bar it without that qualifier.
7. **Subscription sign-in through a vendor's own CLI is allowed by Anthropic for hosted Claude Code** under written conditions. Google's Gemini CLI terms bar other software from using the CLI's sign-in.

## The four groups

**Managed expert-data vendors.** Mercor, Surge, Handshake, Scale, Turing, micro1, Snorkel, Labelbox and Invisible recruit and vet contractors and deliver against a lab's order. None lets an outsider list a finished task. All now sell environments and agentic tasks.

**Environment specialists.** Mechanize, Fleet, AfterQuery, Deeptune, Bespoke Labs, Halluminate and others build environments with employees or vetted contractors and sell them, often exclusively, to one to three labs each. Mercor bought Deeptune in July 2026 and Google was reported in talks for a $1.5B+ Mechanize deal in August 2026.

**Gated marketplace.** HUD DataVendor, described below.

**Open hubs.** Harbor Hub, Prime Intellect's Environments Hub, Kaggle Community Benchmarks, Hugging Face, Inspect Evals. Contribution is public and unpaid, or paid by small bounties from the host.

Enterprise evaluation tools (Braintrust, LangSmith, Arize, Galileo, Patronus) sell software for a company's own evaluations and broker no task content. Vendors such as Veris, Collinear, Patronus and Turing build bespoke simulations for single enterprise customers. No place was found where an enterprise posts an evaluation job to a community, and the sources do not say whether that is an opening or absent demand.

Two directories size the field: [rl-list.com](https://www.rl-list.com/) tracked 38 vendors on 2026-07-15 and [Pavlov's List](https://pavlovslist.com/) had more than 80 startups on 2026-09-11.

## The closest platforms

### Harbor and Harbor Hub

- Apache-2.0 framework from the Terminal-Bench team. 5,823 GitHub stars, about 334 contributors, release v0.23.0 on 2026-09-12 ([repository](https://github.com/harbor-framework/harbor)).
- The Hub is operated by HarborCo Inc., a Delaware corporation, and its [terms](https://hub.harborframework.com/terms) provide for usage-based fees. No funding round was found and no price list is published.
- The Hub lists 331 datasets. The docs list 42 built-in agents, 36 more through the ACP registry, and about 30 sandbox targets.
- **Browser:** launch a hosted job, view trajectories, read leaderboards, store secrets. Hosted runs need an access request: "Click the link in the banner to fill out a google form for access to remote rollouts" ([Hosted Harbor](https://docs.harborframework.com/hosted-harbor/index.md)).
- **Not in the browser:** task authoring and publishing. The [registry announcement](https://docs.harborframework.com/news/harbor-registry.md) says "We don't anticipate that task development itself happens in the registry, but rather on existing version control platforms and then published to the registry, similar to how Docker or PyPI work."
- No fork control, marketplace, bounty or training product was found. Local model servers are not documented.
- Direction: every Hub release since May 2026 moves work from the terminal to a hosted web surface. The September docs "expose an MCP for coding agents", so its answer to authoring friction is a coding agent that writes the task.

### Prime Intellect

- Raised a $130M Series A on 2026-07-08 led by Radical Ventures, total over $150M, and claims over 6,000 customers and over $100M annualized revenue ([announcement](https://www.primeintellect.ai/blog/series-a), company claims).
- Sells compute, sandboxes, inference and hosted training. Environments are the free complement.
- The [site](https://www.primeintellect.ai) describes "One CLI loop: init, develop, eval, push" and "2,500+ community environments on the Hub". An environment is a Python package.
- **Browser:** run a hosted evaluation on an environment the user can write to, view samples and traces.
- **Training:** a full loop on its own compute. Shared LoRA training stops accepting new runs on 2026-10-05 and full fine-tuning is closed beta, a move up-market.
- **Interoperates with Harbor:** the `verifiers` library has a [HarborTaskset](https://docs.primeintellect.ai/verifiers/v1/harbor.md) that loads a dataset by its Harbor registry name.
- **Bounties:** $100 to $500 open, $1,000 to $5,000+ by application, plus a call for sponsors who are matched to builders ([programme post](https://www.primeintellect.ai/blog/scaling-environments-program), 2025-10-27). It runs on a spreadsheet and forms. Whether it is still active was not confirmed.
- **Stated position:** its [hub launch post](https://www.primeintellect.ai/blog/environments) criticises "startups whose business model is to build and sell them exclusively to a handful of large closed labs".

### HUD DataVendor

- HUD raised a $16M Series A on 2026-06-30 ([announcement](https://www.hud.ai/blog/announcing-16m-series-a)).
- [Supply types](https://datavendor.ai/supply-types): "RL environments — runnable agent evaluation environments on managed Harbor or HUD infra, priced per environment" and "Tasksets — reusable task templates for benchmarking, priced per task". Checkout runs through Stripe.
- [Briefs](https://datavendor.ai/what-are-opportunities): "A brief is a buyer-authored request for custom data work. Buyers describe scope, deadlines, visibility, and terms; vendors apply by submitting an offer". Briefs are public or invite-only.
- Vendors are organisations that pass HUD review and sign an NDA. Access to briefs is tiered. Vendors cannot see each other's listings and buyers see redacted previews.
- The research session read a 20% share of each transaction and guidance of $500 to $1,500 per task in the site's help pages. Volume ("millions a month", 50+ businesses) is a company claim.
- Not found there: a public catalogue with visible prices, individual sellers, enterprises commissioning evaluations from a community, or authoring and run-compare tools.
- Read first-hand on 2026-10-04: its home page is headed "Monetize your data supply" and leads with private codebases, with example cards priced from $68k to $220k. Publishing is a five-step form (intent, domain, assets, description, review) for assets a vendor already holds. It is a brokerage for finished assets. It has no tools to build, run or compare a task, so it overlaps with the plan's later market stage and not with the product.

### Open and community platforms

| Platform | Author an agentic task in the browser | Run without a CLI | Pays authors |
|---|---|---|---|
| Harbor Hub | No | Yes, by access request | No |
| Prime Intellect Environments Hub | No | Yes, own environments | Bounties |
| Kaggle Community Benchmarks | Partly: a Python notebook, model-level tasks with tools | Yes, with free model quota | No |
| Hugging Face OpenEnv Hub | No | Try an environment as a human or model | Hackathon prizes |
| Hugging Face Community Evals | No | Partly | No |
| Inspect Evals | No | No | No |
| OpenAI Evals | Prompt-level only | Yes | No |
| Artificial Analysis MicroEvals | Prompt-level only | Yes | No |

Two of these platforms changed recently. [OpenAI's Evals platform](https://developers.openai.com/api/docs/guides/evals) becomes read-only on 2026-10-31 and shuts down on 2026-11-30. [Inspect Evals](https://github.com/UKGovernmentBEIS/inspect_evals) now accepts pull requests "from pre-approved contributors" only.

### The local-model path

- [Unsloth](https://github.com/unslothai/unsloth) (77,196 stars) documents continued pretraining on raw text. Unsloth Studio is a no-code local trainer that turns PDFs into datasets. It has no agent benchmarking.
- Prime Intellect Lab covers four of the five steps for researchers. OpenPipe ART turns trajectories into RL training as a Python library. A Hugging Face trainer skill fine-tunes from a coding agent for $5 to $15 on small models.
- [SWE-Star](https://logicstar.ai/blog/swe-star) trained open models on 250,000 trajectories from an open teacher, a public example of trajectory training that avoids closed-model terms. One 100,000-trajectory run cost about $18,000.
- No product found ties a benchmark score before training to one after training in a single place.

## Demand and prices

| Measure | Figure | Kind | Source |
|---|---|---|---|
| Mercor gross run rate | $2B, June 2026 | Reported | [Dealroom](https://dealroom.co/news/137121-mercor-doubles-to-2b-gross-revenue-run-rate-as-ai-labs-buy-expert-data/) |
| Handshake AI training revenue | About $1B, April 2026 | Reported | [Dealroom](https://dealroom.co/news/127345-handshakes-arr-crosses-1b-as-ai-training-revenue-surges/) |
| Surge AI revenue | $1.2B, 2024 | Reported | [TechCrunch](https://techcrunch.com/2025/09/21/silicon-valley-bets-big-on-environments-to-train-ai-agents/) |
| micro1 run rate | $500M, August 2026 | Company claim | [Forbes Australia](https://www.forbes.com.au/news/uncategorized/this-25-year-old-raised-us100-million-for-his-ai-startup-at-a-us4-billion-valuation/) |
| Snorkel run rate | $375M+, September 2026 | Company claim | [Techstrong](https://techstrong.ai/articles/snorkel-ai-secures-350m-for-more-complex-ai-training-and-evaluation-data/) |
| AfterQuery run rate | $100M+, April 2026 | Company claim | [SiliconANGLE](https://siliconangle.com/2026/04/10/ai-training-data-startup-afterquery-nabs-30m-investment/) |
| Fleet revenue | $60M+ annualised, 2026 | Reported; read from the headline and re-reports only | [The Information](https://www.theinformation.com/articles/reinforcement-learning-gym-startup-buoyed-labs-appetite-training-data-reaches-750-million-valuation) |
| Anthropic environment budget | Leaders discussed over $1B in a year | Reported, September 2025 | [TechCrunch](https://techcrunch.com/2025/09/21/silicon-valley-bets-big-on-environments-to-train-ai-agents/) |
| Price per task | $200 to $2,000 | 18 interviews | [Epoch AI](https://epoch.ai/gradient-updates/state-of-rl-envs) |
| Price per environment | About $20,000 for a website replica, about $300,000 for a complex clone | Interviews | [Epoch AI](https://epoch.ai/gradient-updates/state-of-rl-envs) |
| Exclusivity premium | 4 to 5 times | Two founders | [Epoch AI](https://epoch.ai/gradient-updates/state-of-rl-envs) |
| Expert pay | Above $85 an hour on average at Mercor | Company claim | [TechCrunch](https://techcrunch.com/2025/10/27/mercor-quintuples-valuation-to-10b-with-350M-series-c/) |

Summing the seven run rates above (2.0 + 1.0 + 1.2 + 0.5 + 0.375 + 0.1 + 0.06) gives about $5.2B gross a year. The dates span two years, the figures are before contractor pay, and they cover all human data. The share that is environments or agentic tasks is not published. Use it as an order of magnitude only. No lab budget figure newer than September 2025 was found.

## Legal facts the plan depends on

### Training a model on frontier-model outputs

| Document | Text |
|---|---|
| [Anthropic Usage Policy](https://www.anthropic.com/legal/aup), effective 2025-09-15 | Prohibits "Utilization of inputs and outputs to train an AI model (e.g., "model scraping" or "model distillation") without prior authorization from Anthropic" |
| [Anthropic Commercial Terms](https://www.anthropic.com/legal/commercial-terms), effective 2025-06-17 | Customer may not "access the Services to build a competing product or service, including to train competing AI models", nor support a third party doing so |
| [OpenAI Services Agreement](https://openai.com/policies/services-agreement/), effective 2026-01-01 | Customer will not "use Output to develop artificial intelligence models that compete with OpenAI's products and services" |
| [Gemini API Additional Terms](https://ai.google.dev/gemini-api/terms), effective 2026-03-23 | "You may not use the Services to develop models that compete with the Services" |
| [Google Terms of Service](https://policies.google.com/terms), effective 2026-07-30 | Not allowed: "using AI-generated content from our services to develop machine learning models or related AI technology" |

The same Anthropic commercial terms say the customer "owns its Outputs" and that "Anthropic may not train models on Customer Content", so these clauses limit what an account holder may do with the service and give Anthropic no claim on the outputs. Whether a court would enforce them was not researched. The terms themselves provide for suspension and for termination on material breach (section I).

The Anthropic usage policy clause has no "competing" qualifier, so as written it covers both training on Claude trajectories and training on Claude-generated tasks. None of the documents defines "compete". No public process for Anthropic's prior authorization was found. Evaluating a model with these services is not restricted by these clauses. An open-weight teacher model avoids them, subject to that model's own licence.

### Subscription sign-in inside a hosted platform

- Anthropic's [Claude Code legal page](https://code.claude.com/docs/en/legal-and-compliance): "developers may not collect, store, or intermediate Claude.ai credentials or session tokens — sign-in to a Claude account must complete through Anthropic's own flow." The same page says this does not "prevent an end user from signing in to the unmodified Claude Code binary with their own Claude subscription, including where a platform hosts Claude Code". Anthropic "may do so without prior notice" when enforcing.
- Google's [Gemini CLI terms](https://github.com/google-gemini/gemini-cli/blob/main/docs/resources/tos-privacy.md): "Directly accessing the services powering Gemini CLI (for example, the Gemini Code Assist service) using third-party software, tools, or services (for example, using OpenClaw with Gemini CLI OAuth) is a violation of applicable terms and policies." The sentence is about other software reaching the service through the CLI's sign-in. It does not address an individual running the real Gemini CLI on a hosted platform. The platform uses Antigravity for Google subscriptions and does not offer a Gemini CLI subscription.
- No OpenAI text on ChatGPT-subscription sign-in inside third-party harnesses was found. Its terms forbid sharing account credentials.

The same Anthropic page sets the conditions for a product that runs Claude Code "in hosted sandboxes or other agent infrastructure": "The Claude Code binary must not be modified", and "Each end user must authenticate with their own Anthropic API key, Claude subscription plan credentials, or 3P inference provider credential", with usage "billed directly to the end user". It also says developers "including those using the Agent SDK, should use API key authentication", and directs questions about permitted authentication methods to Anthropic's sales contact.

The platform's subscription route runs each vendor's own CLI as the harness, which is the hosted case that page allows. One point is not settled by the text: the vault holds the user's sign-in token and refreshes one kind of them ([ADR-0008](../adrs/adr-0008-platform-owned-subscription-refresh.md)), and the page says developers may not store Claude.ai session tokens. The [security specification](../architectures/auth-byok-run-security-spec.md) already cites these conditions. That point is a question for Anthropic before Claude subscriptions are offered.

### Training on purchased books

- Two 2025 district rulings found training on books to be fair use on their facts. In Bartz v. Anthropic the purchased books were print copies scanned and destroyed. The [Kadrey v. Meta opinion](https://bpb-us-e2.wpmucdn.com/sites.uci.edu/dist/d/2220/files/2025/07/Kadrey-v-Meta-Platforms-Inc_Redacted.pdf) says the ruling "does not stand for the proposition that Meta's use of copyrighted materials to train its language models is lawful".
- On 2026-09-29 the Third Circuit upheld the ruling against fair use in Thomson Reuters v. Ross, where the trained product competed with the source.
- Neither favourable ruling addressed purchased PDFs with licence terms or technical protection, or sharing a trained model.

### Regulation that creates demand

- EU AI Act obligations for general-purpose models have applied since 2025-08-02. [Article 55](https://artificialintelligenceact.eu/article/55/) requires providers of systemic-risk models to "perform model evaluation in accordance with standardised protocols and tools reflecting the state of the art, including conducting and documenting adversarial testing". High-risk system dates were pushed to 2027-12-02 and 2028-08-02.
- The US federal testing centre at [NIST](https://www.nist.gov/caisi) publishes model assessments about monthly and runs an AI Agent Standards Initiative.
- California SB 53 has been effective since 2026-01-01 (snippet).

## PESTEL

O marks an opportunity and T a threat for General Environments. Implications are the writer's reading.

| ID | Factor | Evidence | Reading |
|---|---|---|---|
| P1 | Political | NIST's centre publishes third-party model assessments about monthly; latest 2026-09-17 | O: agent evaluation is a standing government function |
| P2 | Political | UK AI Security Institute allocated £66M for 2025/26; it funds Epoch's benchmarking hub | O: grants exist for open evaluation work. T: grant-funded free alternatives |
| P3 | Political | The same centre rated DeepSeek V4 about eight months behind the frontier and assesses "adversary" models | T: the strongest open weights are mostly Chinese, which some enterprise buyers avoid |
| E1 | Economic | Vendor run rates near $5B a year; Mercor alone $2B (reported) | O: labs pay for expert-made tasks. T: incumbents hold the lab relationships |
| E2 | Economic | $200 to $2,000 per task; exclusivity at 4 to 5 times | O: a price anchor for a builder's work. T: the premium is for tasks nobody has seen |
| E3 | Economic | Prime Intellect $130M round; Snorkel $350M; HUD $16M; Deeptune bought by Mercor | T: funded players on every side, and consolidation |
| E4 | Economic | Arena (LMArena) reached a $30M run rate four months after launching an evaluation product (reported) | O: a community evaluation site can sell to labs |
| E5 | Economic | Fine-tuning a 1B to 3B model costs $5 to $15 on rented compute; H100 rental near $2 to $3.50 an hour (snippet) | O: the hobbyist loop is affordable |
| S1 | Social | Hugging Face lists 3.12M models; Ollama has 182,177 stars, llama.cpp 130,281, Unsloth 77,196 | O: a large base of people who run and tune local models |
| S2 | Social | Inspect Evals takes contributions from pre-approved contributors only | O: established projects are closing to newcomers |
| S3 | Social | Kaggle Community Benchmarks gives free model quota | T: a free, familiar place to build benchmarks, while bring-your-own-key costs the user money |
| T1 | Technological | Epoch puts open weights about four months behind closed models (2026-05-29) | O: local models are good enough for the example to hold |
| T2 | Technological | OpenAI stopped reporting SWE-bench Verified over contamination and flawed tests (2026-02-23) | O: fresh and private tasks have value. T: community tasks face the same bar on verifier quality |
| T3 | Technological | Harbor ships hosted browser runs, 42 agents and about 30 sandboxes | O: the platform inherits this breadth. T: so does Harbor Hub itself |
| T4 | Technological | OpenAI Evals shuts down 2026-11-30 | O: displaced users of a no-code evaluation builder |
| T5 | Technological | Agent skills work across Claude Code, Codex and Gemini CLI; Harbor exposes an MCP for coding agents | O: plugin packages are portable. T: Hugging Face already ships a training skill |
| En1 | Environmental | IEA expects data-centre electricity demand to more than double by 2030 | Weak T: power limits can slow the fall in compute prices |
| L1 | Legal | Anthropic bars training on inputs and outputs without authorization; OpenAI and Gemini bar it for competing models | T: the training step of the loop is restricted for closed teachers |
| L2 | Legal | Anthropic allows a hosted, unmodified Claude Code with each user's own plan, under written conditions; Google bars other software from using Gemini CLI's sign-in | O: running the vendor's own CLI has a documented basis for Claude Code. T: the conditions can change without notice |
| L3 | Legal | Third Circuit upheld a ruling against fair use for training (2026-09-29); district rulings on books are narrow | T: training on purchased books is unsettled |
| L4 | Legal | EU AI Act Article 55 requires documented model evaluation since 2025-08-02 | O: standing legal demand for evaluation |

## SWOT

Each point names the evidence it rests on.

**Strengths**
- Browser authoring of Harbor tasks with a validity gate. No checked platform has it (closest platforms, above).
- A library of 222 benchmarks split into tasks that open, fork and run, with 3,371 recorded runs (development deployment, 2026-10-04).
- Subscriptions, API keys and local models in one run path. Harbor documents one subscription token and no local models.
- Output is plain Harbor tasks, the format Harbor Hub distributes, Prime Intellect trains on and DataVendor delivers (T3).

**Weaknesses**
- Invite-only development deployment with no public users or revenue.
- Depends on a pinned fork of Harbor and on HarborCo's direction (T3).
- No training product, export or shared-cost runs yet.
- No lab relationships, review workforce or track record with buyers (E1).
- The subscription feature rests on provider terms the platform does not control (L2).

**Opportunities**
- The newcomer on-ramp is unoccupied and incumbents are closing to newcomers (S2, T4).
- A large hobbyist base that already trains local models and has no evaluation loop (S1, T1, E5).
- Labs pay for tasks and public benchmarks are saturating (E1, E2, T2).
- Harbor and Prime Intellect each lack what the other and General Environments supply, and already interoperate (closest platforms).
- Legal demand for documented evaluation (L4, P1).

**Threats**
- Harbor adds a task editor or prices hosted runs for individuals (T3).
- HUD DataVendor holds the gated marketplace position with lab buyers (E3).
- The supply labs pay most for is private and exclusive, which pulls against an open community (E2).
- Provider terms restrict training on outputs and subscription routing (L1, L2).
- Kaggle offers free inference to the same hobbyists (S3).

### What follows

| | Strengths | Weaknesses |
|---|---|---|
| **Opportunities** | Lead with authoring and learning, where nothing competes. Offer the full loop to local-model hobbyists using open teacher models for the training step | Open access and add export first, since both are prerequisites for a community. Hand training to a partner instead of building it |
| **Threats** | Let users publish tasks to Harbor Hub and hand training to a partner such as Prime Intellect. Keep authored tasks private by default so they stay sellable. The owner decided on 2026-10-04 to have no involvement with DataVendor | Keep subscription routing within each provider's written conditions and plan for it to change. Do not build the market before the community exists |

## Arguments against an open marketplace

1. **Secrecy.** Labs buy exclusives and treat task requests as revealing what they train on.
2. **Contamination.** A task that has been public loses value for training and for evaluation.
3. **Review cost.** "Maintaining quality while scaling is the number one bottleneck" (Epoch interviewee). Terminal-Bench 2.0 kept 89 of 229 submitted tasks.
4. **In-housing.** OpenAI is building its own human-data team; labs concentrate spend on a few trusted partners.
5. **Buyer power.** A marketplace helps buyers commoditise sellers, which caps the platform's share.
6. **Fraud.** Contractors pass off model output as human work; labs want provenance.
7. **Rights.** A task built from an employer's code or a vendor's product carries rights that must be checked.
8. **Security.** Mercor's March 2026 breach led Meta to pause work with it.
9. **Shelf life.** Tasks lose value once models pass about 70% on them, so supply must be rebuilt.

## Not established

- HarborCo's funding, hosted-run pricing and any plan for browser authoring.
- DataVendor's real volume, whether individuals can sell there, and its 20% share as re-read by the writer.
- Whether Prime Intellect's bounty programme is active, and its valuation.
- The environment share of vendor revenue, and any lab budget figure after September 2025.
- What "compete" means in the OpenAI and Google terms, and how Anthropic's prior authorization is obtained.
- OpenAI's position on subscription sign-in inside third-party harnesses.
- Enterprise demand for evaluations commissioned from a community: no evidence either way.
