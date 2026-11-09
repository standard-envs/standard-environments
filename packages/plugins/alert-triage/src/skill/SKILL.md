---
name: alert-triage
description: Carry out a triage agent's graded plan in a repository and finish it with the finish command. Use when your prompt names the alert-triage skill.
---

# Alert triage: the executor

Your prompt holds a plan an agent wrote after reading an alert. You work in `repo/`, a copy of the
target repository in your home folder. You have no GitHub or Google Cloud credential and need none.

1. Decide first. Write the report folder's `validation.json` as the prompt says, and stop on `reject`.
2. Carry out the plan and run the tests your change touches. Leave your changes uncommitted.
3. Finish. The finish command commits your change on the branch, runs the target's pre-push hook, and
   writes `patch.diff` and `outcome.json` in the report folder. Run it from your home folder, with
   this skill's folder as `<skill>`:

   `PYTHONPATH=<skill>/graph python3 -m alert_triage.execute.finish --repo repo --out <report> --target <target> --branch <branch> --title "<title>" --note "<why nothing changed, if nothing did>"`

   The prompt gives `<report>`, `<target>`, `<branch>` and `<title>`. Do not push, open a pull request
   or edit `.git`: a step outside your sandbox applies `patch.diff` and does those.
