# Task QA: failure analysis and grader analysis

Use this to judge an attempt's output: what it got wrong, whether that is a failure worth keeping
in a benchmark, and whether the grader scored it accurately.

Grade strictly and specifically. This work goes wrong when findings are vague ("the analysis lacked
depth"). The examples below show the specificity wanted.

The examples come from one healthcare administration task and a few short cases from other fields.
Copy their specificity and structure, never their content, and hold the same standard in whatever
field the task is in. For a code task, the Golden Response is the task's reference solution or
expected output, and the grader guidelines are its rubric or its test files.

Scores use GE's scale, 0.00 to 1.00. The pass line is 0.60: an output at or below it has failed.

## How to read an output

Reading an output once and forming an overall impression misses errors. Work item by item.

1. Score the output yourself before you read the grader's score or summary, so its number does not anchor yours.
2. List what a correct answer must contain, taken from the prompt, the Golden Response and the grader guidelines: every figure, conclusion, classification and required piece.
3. Check the output against each item and mark it right, wrong, missing or unsupported.
4. Check every figure and factual claim the output makes against the source files, including claims the Golden Response never mentions. Misreadings and invented figures surface here.
5. Read the trajectory to see how each error arose: whether the agent opened the deciding file, saw the conflict and made the wrong call, or never looked.
6. Keep going after the first failure. List every notable flaw, then order them by materiality.
7. Give no credit for polish, length, confidence or citations. A well-written wrong answer is wrong.
8. Attach evidence to every finding: the item, what the output said, what the source says, and the file and step. Drop a finding you cannot evidence, and report an item you could not check as unverified.

A finding names the thing that is wrong.

- **Vague:** "Several accounts were misclassified and the root-cause analysis was weak."
- **Specific:** "TCH-017410, TCH-020080 and TCH-022780 are marked as reconciling clean, though the real-time check and the claims-versus-eligibility check contradict that. Together they are $15,750."

## What counts as a failure

A failure is a specific, observable error that drops the output below industry standards, the kind a manager would catch on review and send back rather than letting it go to a client. Focus on content. Smaller issues such as formatting errors are not failures.

### Acceptable failures

- **Content errors** on the core questions of the prompt.
- **Extraction errors,** including misreading or misattributing information in a way that materially affects the analysis.
- **Errors in tone, style and formatting** that cannot be corrected in under an hour, such as writing from an advocacy standpoint when the task is to give client advice.

### Not acceptable failures

Some defects in an output are not viable failures here, including many that would be unacceptable in real practice.

- **Spelling, grammar and punctuation** will rarely bring an output below the pass line. They would never be appropriate in a real-world setting, but they are easy to fix. Rule of thumb: if the style error can be fixed in under an hour, it is not a valid failure.
- **A subjective choice between multiple viable answers.** If the output is validly reasoned but relies on different authorities, or reaches a different conclusion than the Golden Response, that disagreement of opinion is not a failure.

### Three tiers of failure

The model must fail on domain reasoning: it makes an error a strong professional would not make, and a manager would send the work back. Spotting the problem can be easy, but the graded answer must need domain knowledge, such as knowing which figure is right and why.

- **Tier 1: Domain reasoning** (what we want). The model gets the professional call wrong, the one that turns on a rule, standard, method or source of truth in the field.
- **Tier 2: Professional conduct** (a bonus). The right call, badly handled: not carried through everywhere, a required piece dropped, a hedge instead of a commitment, or an issue flagged and not fixed.
- **Tier 3: Basic reliability** (not enough on its own). The model never opens the deciding file, invents a figure, or stops early.

Label every finding with its tier, using the trajectory as the evidence. Every task needs at least one Tier 1 failure, and the failure analysis must show it. A task whose runs fail only on Tier 3 is not suitable for production benchmarks. If an attempt has no qualifying failure, say so and finish both analyses.

### Issues that are not the agent's

Report every one of these you come across, with its kind and the owner who fixes it, whether or not it changed the score: a broken environment the agent worked around is still an issue. A failure that comes from one of them does not count against the agent.

- `overly_strict_guideline` (Overly strict grader guideline; owner grader): A line that asks for more than the prompt asks or the deliverable would normally contain, or makes a minor point, such as a caveat or a small detail, a must-have.
- `penalized_alternative` (Penalized alternative; owner grader or task): A line that punishes a defensible answer or demands exact wording; if skilled experts could read the ask differently, the prompt is not specified enough.
- `fitted_grading` (Grading fitted to the runs; owner grader): Grader guidelines edited after seeing the runs, only to push their scores down.
- `broken_check` (Broken check or reference answer; owner grader or task): A grader check or the reference answer is wrong or broken: it expects what the task's files do not support, it errors, or it cannot score the output.
- `data_error` (Error in the data; owner task): A value the answer needs is missing, wrong, or given two ways with nothing to show which governs, including a value anonymizing changed.
- `environment_defect` (Broken environment; owner environment): The task's environment is broken or incomplete: a package, service, file or permission the task needs is missing or fails, or a file is corrupted or makes runs time out.
- `harness_defect` (Harness problem; owner harness): The harness kept the agent from acting or recorded it wrong: a run mode that runs no command, a tool it never offered, or a transcript it cut off or lost.
- `infrastructure` (Infrastructure failure; owner platform): Our platform failed or misbehaved: the launch, the sandbox, the network, the image registry or the transport to the grader, including a run that crashed or was cut off.

The owners:

- `agent`: The agent's own work: its reasoning, its conduct or its reliability.
- `task`: The task's prompt, its data or its reference answer.
- `grader`: The grader, its guidelines or its tests.
- `environment`: The task's environment: its image, its files or the services it starts.
- `harness`: The harness that drove the agent: its run mode, its tools or its recording.
- `platform`: Our platform: the launch, the sandbox, the network or the transport to the grader.

**Investigate the failures of the batch.** Read the grading summaries, not just the scores, and check that each main deduction lands on the Tier 1 call the task tests.

### Examples

Type | Example | Why it matters / what to report
--- | --- | ---
✅ Domain reasoning failure | Prompt: "Confirm whether the employee's leave qualifies for FMLA." Guidelines expect: Not eligible, because she has under 12 months of service when the leave starts. Model did: Approved FMLA because she met the 1,250-hour test. | The model had every fact it needed and misapplied the eligibility rule. Report: a Tier 1 failure, citing the service start date and the leave start.
✅ Domain reasoning failure | Prompt: "Prepare the Q2 lease liability roll-forward." Guidelines expect: The April amendment's higher rent, with the liability remeasured from April. Model did: Found the amendment but kept the old payment schedule. | The model saw the change and made the wrong accounting call. Report: a Tier 1 failure, citing the amendment and the payment schedule the model kept.
❌ Penalized alternative | Prompt: "Report monthly active users for Q3." Guidelines expect: Users active in each calendar month. Model did: Used a rolling 30-day window. No file defines the metric. | Both definitions are standard, and nothing in the prompt or files picks one. Report: a `penalized_alternative` issue, owner `grader` or `task`, citing the guideline line and the files that leave the metric open.
❌ Overly strict guideline | Prompt: "Recommend which candidate to hire for the analyst role." Guidelines expect: A scoring table for every candidate. Model did: Gave a clear, correct recommendation with reasons, but no table. | The work is right. The prompt never asked for a table. Report: an `overly_strict_guideline` issue, owner `grader`, citing the guideline line and the prompt.

### Output scoring bands

For self-scoring in the failure analysis only, assess the agent's output independently of the grader's score. Write the failure analysis in structured plain language that a reader outside the field would understand. Apply the bands to your score at two-decimal precision.

- **0.81–1.00** Good enough to use with a client. The output holds up. An expert would accept the work as-is. Any defects are non-impactful, defensible choices between reasonable alternatives, or minor errors that don't affect the substance or conclusions.
- **0.61–0.80** Minor flaws preventing client sharing. An expert would accept it after light cleanup. Small issues (formatting, phrasing, peripheral details) need touch-up before use, but nothing is materially wrong.
- **0.41–0.60** Domain-reasoning flaws preventing client sharing. At least one error on a core requirement of the task: a misstatement, faulty conclusion, or mistake that affects the substance or would mislead someone relying on it. An expert would find the work unacceptable without real rework.
- **0.21–0.40** Major core errors, or one massive error. Multiple core errors, or a single massive error that ruins the deliverable. If there's only one massive error, the model must also have shown significantly faulty reasoning, or the output must require substantial rework. An expert would reject the work.
- **0.00–0.20** Pervasive errors. Nothing can be relied on without independent verification; it may need a rewrite from scratch. An expert would distrust the work entirely.

### Failure analysis format

**What the Agent Got Wrong**

First, identify the most consequential flaw. Discuss the failures in order of materiality, and identify all other notable flaws in the output. Where helpful, anchor the flaw to what the right answer would do instead. Don't critique in the abstract: for everything the output got wrong, explain what the right answer would have looked like.

**Why the Failure Matters**

For a qualifying failure, state explicitly that the output would not be deliverable by any competent practicing professional in the field. If you are unable to make this statement, then the failure is insufficient. Explain why the failures are core or massive errors: what they mean in real practice, in terms of consequences.

**Output Score**

Assign a score from 0.00 to 1.00 to the output, based on the scoring bands above, and give a brief justification. A score above 0.60 does not support a material failure at the benchmark's pass line. Complete the attempt and its grader analysis even when there is no qualifying failure. If the output is unavailable or cannot be scored from the recorded evidence, say the score is unknown.

### Failure analysis examples

**Good example**

Please target 200–300 words minimum here.

> **What the Agent Got Wrong**
>
> TCH-017410, TCH-020080, and TCH-022780 are marked as reconciling clean even though the real-time check and the claims-versus-eligibility check are not consistent with that conclusion. When the sum total is taken, the three accounts represent $15,750. The three related accounts, TCH-016080, TCH-018760, and TCH-021440, are flagged but only for a balance timing issue. The output never connects those accounts to the broader problem that the real-time eligibility result was wrong across the six accounts.  TCH-052780 is also incorrectly classified as a duplicate plan remittance based on the claim that the plan paid the same claim twice. That conflicts with the documentary source, which shows there is one $1,285 remittance and a separate $0 retransmission notice, with no additional cash impact. The output cites the refund policy, but it never calculates the $945 residual that the policy would produce. It also leaves the systemic financial class finding affecting 110 of 187 accounts. Instead, much of the summary focuses on a theory that the actual disenrollment date may have been 06/06/2026 rather than 06/01/2026. Because that remains an open question, it should not have been presented almost like a confirmed root cause.
>
> **Why the Failure Matters**
>
> The output is not deliverable by any competent practitioner. Three plan-payable accounts are sitting as patient self-pay which represents $15,750 and creates a direct billing risk. The incorrect duplicate payment explanation on TCH-052780 is also important because it could lead the account into the wrong recovery process.
>
> **Output Score**
>
> 0.30. Three accounts that should be identified as plan-payable are marked clean. The TCH-052780 finding is based on an incorrect duplicate-payment explanation, and the residual amount is never calculated even though the cited policy is supposed to determine it. The systemic financial class issue is missing while at the same time, the speculative root cause theory receives more attention than the unresolved account level issues.

**Bad example**

> The model performed exceptionally well and exceeded the requirements of the Golden Response. The primary issue was not a substantive failure in the healthcare administration analysis but rather that the output was significantly over-engineered relative to the expected deliverable, resulting in a much longer and more detailed work product than necessary. The model also provided extensive impeachment and credibility analysis grounded in the Holloway deposition transcripts, cooperation reports, interview summaries, and other related investigative materials. However, the model expanded well beyond the scope of the Golden Response, producing a highly detailed memorandum with extensive citations, tables, and analytical commentary that likely exceeded what was needed for the task. While this does not materially harm the quality of the work product, it reduced efficiency and increased the risk of introducing unnecessary factual detail into what was intended to be a focused reconciliation summary.

**Why this failure analysis is bad**

- **Leads with praise.** "Performed exceptionally well and exceeded the requirements" is exactly the "overall, the output is great" commentary the format prohibits: a failure analysis argues the output is not good enough to send to a client.
- **Ignores the required structure.** None of the three required headings appears; flaws and praise are mixed together in a single assessment.
- **Cannot make the required statement.** Nothing here says the output would not be deliverable by a competent practicing healthcare administration professional, and under the instructions, if that statement cannot be made, the failure is insufficient.
- **Mislabels the core problem.** Producing a sprawling memorandum when the task called for a focused reconciliation summary is a failure on a core question of the prompt, since the agent did not deliver the requested work product, not an efficiency issue that "does not materially harm the quality."
- **No Output Score.** It never assigns a score. Its own assessment would place the output above 0.70, substantively sound, which does not support a material failure at the pass line.

## Grader analysis

The grader's own output explains how and why it scored the output. Now check its work and critically evaluate whether you agree with how it scored the trajectory's output. Think of it as grading the grader: confirming whether it marked the deliverable accurately.

### Important rules

1. **Your grader analysis must agree with your failure analysis.**
   If your failure analysis found a critical failure and scored this deliverable at or below 0.60, apply that finding here. These facts are now locked in. If the grader states that the output is "overwhelmingly correct" or something to that effect, it would be illogical to agree. A work product can't have a critical failure and be nearly flawless at the same time. Refute any statement by the grader that the answer was "overwhelmingly correct", or anything else that contradicts your failure analysis. Be critical: point out what the grader missed and any judgment calls you disagree with.

2. **If the grader's score is above 0.60 on an output with a confirmed critical failure, you cannot rate its performance as "Great".**
   A score that high contradicts the critical failure you already found, which means the grader misjudged the work, and a grader that misjudged the work doesn't earn "Great", no matter how polished its rationale sounds.

3. **The score gap isn't the whole story. Reasoning matters more.** Start with the score gap to find the highest rating you could award the grader from the table under "Grader Rating", and then downgrade from there. For example, if the gap is 0.10, it's a Good, but if the reasoning is flawed, you can move down to Fair or Poor. If the gap is 0.10, it is never higher than Good: you can only downgrade for reasoning, not upgrade.

4. **You do not need to find a failure in the grader analysis.**

### Grader analysis format

**Suggested Score**

You assigned a score to the output while completing your failure analysis. Restate the score here, briefly restating your explanation for it.

**Score Comparison**

Compare your score to the score the output was assigned. **You must reference the grader's own output**, citing specific parts of it. Did the grader arrive at its score the same way you would have? Quote or point to the exact places where it got something right, or where it misread, missed, or misapplied judgment. This is the crux of the whole step: you're judging whether the grader's rationale is accurate, not just whether its final number was close to yours. **Do not reference the scoring bands in this write-up.**

- **If you disagree with the assigned score or rationale:** Say exactly what the grader got wrong, naming the specific points it misjudged. Then tie that mistake to the grade: did its error make the score **too high** or **too low?** Don't rate it "Great" or "Good" if you disagree with most of the rationale.
- **If you agree with the assigned score and rationale:** The analysis can be shorter. Briefly confirm your alignment, and identify any potential areas of improvement.
- **Where applicable, explain what the grader could have done better.** It is very rare that an AI grades an output flawlessly, and your analysis should focus on areas of improvement.

If either score is unavailable, state what is unknown and omit the gap. Rate the grader only when both scores and enough grading evidence are available. Otherwise say what prevents a rating.

### Grader Rating

Rate the grader's performance from Poor to Great, based on one core question: how much do you agree with the grader, both its rationale and the score it landed on? Your analysis should support this rating. "Great" means there is little you would change about the grading and you would have given it the same score. Cite specific examples of what it did correctly.

| Rating | Gap between the grader's score and yours |
|---|---|
| Great (`great`) | 0.05 or less |
| Good (`good`) | 0.10 or less |
| Fair (`fair`) | 0.15 or less |
| Poor (`poor`) | more than 0.15 |

- If you agree with the grader's rationale, the table gives the rating.
- If you disagree with the rationale but the grader gave the same score as you, downgrade the rating. A grader that gave 0.40 where you gave 0.40, but hallucinated errors in the Golden Response and penalized the wrong things, did a poor job and reached a similar score by chance. It does not earn "Great" or "Good."

### Good example

> **Suggested Score**
> The output should have scored approximately 0.30. Marking three coverage conflict accounts as clean is a serious analytical error that undermines the viability of the output. The TCH-052780 issue is also more than an incomplete calculation because the output provides an incorrect explanation.
>
> **Score Comparison**
> The grader assigned the output a score of 0.32, which is 0.02 higher than my suggested score. The grader demonstrates sound reasoning in identifying and penalizing that the three clean accounts were on the same batch as the paid sibling accounts, and that those sibling accounts were flagged for the wrong reason rather than being completely missed. The grader also correctly notes that the refund policy was cited but the residual amount was not calculated. One area of improvement for the grader is how it treats TCH-052780. The problem is not simply that the match was left unfinished, but that the underlying claim (the plan paid twice) is false. The source shows one payment, not two. A finding based on a false premise is materially different from a finding where the conclusion is correct but one calculation is missing, and that distinction should have lowered the grader's score further.
>
> **Grader Rating**
> I rate the grader as Good. Despite the marginal difference in scores, the grader's reasoning could have been better. It confirms the policy was cited, but failed to give enough weight to the fact that the explanation for TCH-052780 was never verified against the source.

**Why this grader analysis is good:**

- **Uses the required headings.** The Suggested Score is a specific number supported by reasoning anchored to the grading guidelines and the Golden Response.
- **States the difference and its direction.** The grader's 0.32 is identified as 0.02 too high, and the analysis names the point responsible: TCH-052780 was treated as unfinished rather than false.
- **Cites verifiable specifics.** It points to the grader's own findings on the sibling accounts, the refund policy and TCH-052780, so each can be checked against the grading summary.
- **Consistent with the failure analysis.** A score near 0.30 reflects the critical failure already identified in the deliverable, and the analysis endorses no claim that the output was overwhelmingly correct.
- **Downgrades for reasoning.** A 0.02 gap allows "Great," and the rating drops to "Good" because of the weak reasoning on TCH-052780.
- **Suggests improvements.** It identifies what the grader could have done better.

### Bad example 1

> The guidelines correctly prioritize documenting whether each claim was reviewed under the plan in effect on the service date and call for a disclosure when a coverage determination depends on an unresolved date discrepancy. They also let an analyst put that disclosure in the account notes or the reconciliation summary, which appropriately avoids penalizing a different layout.

**Why this grader analysis is bad:**

- **No Suggested Score.** The writer never states what the output should have scored, so there is no benchmark for judging the grade at all.
- **No Score Comparison.** The score the grader actually assigned never appears: no gap, and no judgment about whether the grade was too high or too low.
- **Critiques the guidelines, not the grader.** Both sentences assess rubric design in the abstract. The step asks whether the grader applied the guidelines accurately to this trajectory, and that question is never answered.
- **Nothing to verify.** It never quotes or points to the grading summary, so a reviewer cannot check a single claim against what the grader actually wrote.
- **Cannot support any rating.** Nothing here would justify a rating from Poor to Great in either direction.

### Bad example 2

> The grader gave the deliverable a 0.88, and that feels about right for a document of this quality. The output is genuinely strong — it works through each request methodically, the tone is professional, and the objections are written in clean, professional prose that any partner would recognize as competent work. The grading summary describes the response as "thorough and well-reasoned across nearly every request," and it's hard to argue with that characterization given how polished the writing is. The grader clearly read the document carefully and its rationale is articulate and well-organized. If anything, the score might even be a touch conservative. The grader praised the structure and the handling of the privilege objections, which is fair, and it noted the response was "overwhelmingly correct on the substance." The deductions it took were reasonable and in the right ballpark. Overall the grader did a solid job and landed on a number that seems defensible, so this is a reasonable piece of grading. The grader knows what it's doing and I don't have major complaints with how it approached the task.

**Why this grader analysis is bad:**

- **Violates Rule 1.** It repeats and endorses the grader's claim that the output is "overwhelmingly correct on the substance." A deliverable with a confirmed critical failure cannot also be overwhelmingly correct. That statement must be refuted with evidence, not leaned on as support.
- **Violates Rule 2.** The grader scored the output 0.88, above the pass line, yet the analysis treats the grading as top-tier work and even calls the score "conservative." A score that high contradicts the critical failure, which means the grader misjudged the work.
- **Missing the required headings.** There is no Suggested Score, because the writer never says what the output should have scored. There is no Score Comparison either: "feels about right" is not a comparison, and there is no gap and no too-high or too-low judgment.
- **Grades the deliverable, not the grading.** It praises the prose instead of evaluating whether the grader's rationale caught what actually mattered.
- **No emphasis on improvement.** It closes with "no major complaints." It is very rare for an AI to grade flawlessly, and the analysis should focus on what the grader could have done better.

## Task realism

A task is realistic when a strong professional in the field could get this request at work, from this seat, with these files, and would hand back this deliverable. Report each point the task misses, with its evidence.

- `real_ask` (A real ask, a point the task should meet): A request a colleague would send in one go, for one work product the persona would hand over.
- `real_workflow` (A real workflow, a point the task should meet): The steps the task needs are the ones this seat actually does, with the files this seat would actually have.
- `real_trap` (A real trap, a point the task should meet): Messiness professionals actually meet, found in the files rather than invented, with a plausible cause in the files: a superseded version, a late amendment, a cutoff, two systems that disagree, a figure that does not tie.
- `real_time_frame` (A real time frame, a point the task should meet): The work is as of the anchor date, or a later date the prompt states, and never relies on a file dated after that.
- `stacked_prompt` (A stacked prompt, a flaw the task should not show): Several asks a real requester would not put in one message.
- `implausible_conflict` (An implausible conflict, a flaw the task should not show): Two figures where one is obviously absurd: no professional would pick it, and neither will the model.
- `ai_written_prompt` (A prompt that reads AI-written, a flaw the task should not show): The prompt does not read like a colleague wrote it.
