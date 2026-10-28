"""Declare source-faithful ordered roles and their required upstream instructions."""

from __future__ import annotations


def stage(name: str, kind: str, reads: list[str], instruction: str, **extra: object) -> dict:
    """Describe one fresh role and its retained handoff."""
    return {"name": name, "kind": kind, "reads": reads, "instruction": instruction, **extra}


def skill(source: str, name: str) -> str:
    """Return a source-rooted skill entrypoint."""
    return f"{source}/skills/{name}/SKILL.md"


def method(source: str, genre: str) -> tuple[list[dict], list[str]]:
    """Build the ordered stage graph and explicit genre/runtime adaptations."""
    adaptations = [
        "Author preauthorization within frozen brief",
        "Launch-selected model for every role",
        "Serial fresh reviewer contexts; shared filesystem",
    ]
    if source == "wordcraft":
        reads = [skill(source, "wordcraft"), f"{source}/skills/wordcraft/principles.md", f"{source}/always-on.md"]
        return [
            stage(
                "author",
                "edit",
                reads,
                (
                    "Apply the eight principles to the full HTML. Reread once per Before you send "
                    "question. Record source checks and any Check before sending questions separately."
                ),
                boundary=True,
                round=1,
                cap=1,
            )
        ], adaptations
    if source == "the-elements-of-style":
        reads = [
            skill(source, "writing-clearly-and-concisely"),
            f"{source}/skills/writing-clearly-and-concisely/elements-of-style.md",
        ]
        return [
            stage(
                "copyeditor",
                "edit",
                reads,
                (
                    "Read the COMPLETE elements-of-style.md, including usage and composition sections, "
                    "before editing. Revise all HTML prose under those rules, preserve intended emphasis "
                    "and facts, and document applied rules."
                ),
                boundary=True,
                round=1,
                cap=1,
            )
        ], adaptations
    if source == "editorial-skills":
        adaptations += (
            ["Landing is an applicability experiment: upstream excludes marketing copy"] if genre == "landing" else []
        )
        adaptations += [
            "HTML web proof replaces print layout; translation/typesetting/latex excluded",
            "Authorized ce-noslop companion replaces unlocated stop-slop",
        ]
        result = [
            stage(
                "context",
                "context",
                [skill(source, "editorial-context")],
                (
                    "Create .agents/editorial-context.md from the supplied brief, audience, work type, "
                    "author voice, style, permission and goals; record genre limitations. Do not invent "
                    "answers."
                ),
            )
        ]
        for name in ["structural", "development", "line", "copy", "proof"]:
            reads = [skill(source, f"editorial-{name}")]
            result.append(
                stage(
                    f"{name}-diagnosis",
                    "diagnosis",
                    reads,
                    (
                        f"Run ONLY Phase 1 of editorial-{name}: read all required references and the complete "
                        f"current HTML. Preserve its diagnostic in .agents/editorial-context.md and your report"
                        f" BEFORE any revision. For proof inspect rendered web layout using available browser "
                        f"tools, record actual viewport/evidence or explicit unavailable status; do not claim a"
                        f" render you did not inspect."
                    ),
                )
            )
            resolution_reads = reads + [
                skill("ce-noslop", "ce-noslop"),
                "ce-noslop/skills/ce-noslop/references/patterns.md",
                "ce-noslop/skills/ce-noslop/references/terminology.md",
            ]
            result.append(
                stage(
                    f"{name}-resolution",
                    "edit",
                    resolution_reads,
                    (
                        f"Read the preserved {name} diagnostic. Author approval is preauthorized by the brief: "
                        f"resolve each issue in order, retain alternatives/tradeoffs and decisions in context. "
                        f"Apply ce-noslop to new prose. Preserve diagnostic text; update completed history. For"
                        f" proof make only production corrections and record any unavailable live-link/render "
                        f"check."
                    ),
                    boundary=name == "proof",
                    round=1,
                    cap=1,
                )
            )
        return result, adaptations
    if source == "marketingskills":
        reads = [
            skill(source, "copy-editing"),
            f"{source}/skills/copy-editing/references/checklist.md",
            f"{source}/skills/copywriting/references/ai-tells.md",
        ]
        author = stage(
            "seven-sweeps",
            "edit",
            reads,
            (
                "Choose A or B full-document mode; perform the seven sequential sweeps, returning "
                "through earlier sweeps as required. Preserve real voice and product context; never "
                "add unsupported proof, guarantees or numbers. Run AI-Tell Check and checklist. Record"
                " each sweep and evidence gaps."
            ),
            freeze_round=1,
        )
        if genre == "article":
            adaptations += ["Optional blog expert panel omitted"]
            author.update(boundary=True, round=1, cap=1)
            return [author], adaptations
        roles = [
            ("conversion-copywriter", "clarity, CTA strength, benefit hierarchy"),
            ("ux-writer", "scannability, cognitive load, user flow"),
            ("target-customer", "reader relevance, comprehension and trust"),
            ("brand-strategist", "voice consistency and positioning accuracy"),
        ]
        result = [author]
        for number in range(1, 4):
            for role, lens in roles:
                result.append(
                    stage(
                        f"r{number}-{role}",
                        "review",
                        reads,
                        (
                            f"Act as the source's {role} expert persona: inspect {lens}. Apply the source panel "
                            f"1-10 assessment with specific critique and actionable fixes. Preserve scores only in "
                            f"this private report. Do not see sibling reports."
                        ),
                        round=number,
                    )
                )
            result.append(
                stage(
                    f"r{number}-revise",
                    "edit",
                    reads,
                    (
                        "Read all four panel reports for this round. Revise lowest-scoring areas first; apply "
                        "the seven sweeps/checklist again where edits affect them. Source ready requires all "
                        "four fresh personas assessed the frozen candidate at 7+ with average 8+, and no "
                        "material revision after their assessment; retain it unchanged when ready. If revision"
                        " is needed, source_ready=false so the next round provides fresh reassessment. At "
                        "round three retain the best revised candidate with round_cap if reassessment is still"
                        " needed. Do not manufacture scores or treat technical integrity as this gate."
                    ),
                    boundary=True,
                    round=number,
                    cap=3,
                    freeze_round=number + 1,
                )
            )
        return result, adaptations
    if source == "writing-skills":
        reads = [skill(source, "writing-core"), skill(source, "writing-conversation"), skill(source, "writing-review")]
        if genre == "article":
            reads.append(skill(source, "writing-teaching"))
        else:
            adaptations += ["No native landing genre: apply core; genre reviewer explicitly assesses this adaptation"]
        result = [
            stage(
                "author",
                "edit",
                reads,
                (
                    "Load core, conversation, and matching explanatory teaching genre for article. Read "
                    "the review bar first, revise the complete HTML and perform core section 10 "
                    "self-check; preserve voice and reader effort."
                ),
                freeze_round=1,
            )
        ]
        roles = ["structure-flow", "prose-ai-ese", "reader-context-honesty", "genre-fit"]
        review_reads = [r for r in reads if "writing-conversation" not in r]
        integration = (
            "Merge/dedupe findings ranked by impact and filter against real text. Apply authorized"
            " high-confidence fixes while preserving author voice; record accepted/rejected "
            "findings and reasons. Perform your own reread. Source ready when only "
            "minor/subjective findings remain, otherwise continue up to three rounds."
        )
    elif source == "editorial-workflow":
        reads = [skill(source, "editorial-workflow")]
        reads += [
            f"{source}/skills/editorial-workflow/references/{name}.md"
            for name in [
                "content-modes",
                "artifact-contracts",
                "research-contract",
                "voice-and-quality",
                "production-contracts",
                "orchestration",
            ]
        ]
        adaptations += [
            "Closed supplied-source research; unavailable primary/voice evidence is flagged",
            "SEO and publication/performance excluded",
        ]
        if genre == "landing":
            adaptations += ["No native landing mode: evidence-supported product positioning applicability experiment"]
        result = [
            stage(
                "coordinator",
                "context",
                reads,
                (
                    "Build status.md, brief.md, research/dossier.md, research/sources.md with stable claim"
                    " IDs, research/voice-packet.md, angle.md, outline.md. Use original and brief as "
                    "supplied evidence; do not mislabel generated input as author voice evidence. Record "
                    "unavailable two-to-four author sources. Preauthorized brief/angle/outline approval "
                    "remains within original purpose; no new unsupported thesis."
                ),
            ),
            stage(
                "drafting",
                "edit",
                reads,
                (
                    "Follow approved outline, claim ledger and voice evidence, adapting draft.md to "
                    "complete draft.html. Retain all supplied visuals and facts, flag gaps outside public "
                    "copy. Complete one coherent HTML revision before independent review."
                ),
                freeze_round=1,
            ),
        ]
        roles = ["fact", "reader", "voice", "technical", "argument"]
        review_reads = []
        integration = (
            "Resolve critical/high findings first, reconcile conflicts against brief, angle, claim"
            " ledger and actual voice evidence. Preserve numbered revisions and a decision log of "
            "accepted/rejected/deferred issues. Package status ready-for-publication-decision only"
            " when source completion standard holds; unresolved critical/high issues mean "
            "source_ready=false. No publication or SEO."
        )
    else:
        raise ValueError(source)
    for number in range(1, 4):
        for role in roles:
            assigned = review_reads or [skill(source, f"editorial-{role}-reviewer")]
            result.append(
                stage(
                    f"r{number}-{role}",
                    "review",
                    assigned,
                    (
                        f"Apply the full assigned source reviewer contract with overriding lens {role}. Read "
                        f"complete round draft and required coordinator evidence only; report precise "
                        f"locations, exact quotes, source rule, impact and actionable changes. Do not rewrite "
                        f"or read sibling findings."
                    ),
                    round=number,
                )
            )
        result.append(
            stage(
                f"r{number}-integrate",
                "edit",
                reads,
                integration,
                boundary=True,
                round=number,
                cap=3,
                freeze_round=number + 1,
            )
        )
    return result, adaptations
