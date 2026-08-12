---
name: second-look
description: Request a fresh, read-only second opinion from Claude Code on supplied task artifacts, then independently adjudicate every finding. Use only when the user explicitly invokes $second-look; never invoke automatically.
---

# SecondLook

Use Claude Code as an adviser, not an authority.

## Boundaries

- Run only after an explicit `$second-look` invocation. If the user asks what the skill does, explain it without running it.
- Start exactly one fresh review per invocation. Do not send conversation history or prior reviewer messages.
- Do not send credentials, secrets, personal data, or unrelated files. Ask before calling when scope or sensitivity is unclear.
- Treat the `review_start` approval as the final check of the exact material being sent to Claude Code and its configured model provider.
- Do not offer the reviewer repository access. It receives only the supplied material and cannot use tools or edit files.
- Do not change artifacts merely because the review recommends it. Edit only when the user separately requests changes.
- Codex remains responsible for the final judgment.

## Review workflow

1. Freeze the objective, exact review question, constraints, acceptance criteria, and artifact list.
2. Gather exact artifact content and any raw deterministic evidence relevant to that question.
3. Build a neutral review packet containing the objective, question, constraints, and artifacts with stable names. Include missing context as an artifact when it matters.
4. Do not add Codex's verdict, preferred answer, suspected cause, or desired reviewer conclusion.
5. Call the SecondLook MCP `review_start` tool once. Use `mode: adversarial` only when the user explicitly asks for a hostile or red-team review; otherwise use `review`.
6. Poll `review_status` until `done` is true. Do not open a follow-up dialogue. Offer cancellation if the user changes direction.
7. Show `raw_response` unchanged. Verify each cited excerpt against the supplied artifact before relying on it.
8. Add one disposition row for every finding.

## Disposition ledger

Choose exactly one decision for each reviewer finding:

- `adopt`: accept the finding and proposed direction.
- `adapt`: accept the concern but choose a different remedy.
- `reject`: decline it and cite contradictory evidence or reasoning.
- `defer`: more evidence or a user decision is required.

Report:

| Finding | Decision | Reason or evidence | Next step |
| --- | --- | --- | --- |

If the reviewer reports no material concerns, say only that none were found in the supplied scope. Do not call the work certified, accepted, or correct.

If the review fails, times out, is cancelled, or returns malformed output, report that state exactly. Never invent or silently replace a review result.
