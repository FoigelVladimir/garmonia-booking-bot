# Chat booking navigation review

* Author: Fedor
* Date: 2026-11-13
* Status: Scope and readiness confirmed by the user; all seven independent reviews completed.

The completed [synthesized review](chat_review/concepts_brief.md) contains the transition map, four main findings, six minor findings, and one confirmation-lifetime policy choice. [Parent reproductions](chat_review/root_reproductions.md) document the offline checks. Application changes remain outside this review.

## Working hypothesis

The alternative booking flow entered through `/simple` should let a guest complete, revise, cancel, pause, and resume a request without losing answers, repeating completed questions unnecessarily, or encountering buttons that lead back to the same screen without a purpose. Every visible action should have a defined destination that matches the current context, including the difference between initial entry and editing a completed request.

## Scope

Review bath-only, cottage-only, and combined requests. Cover service selection, dates, time, duration, guest counts, wishes, contact entry and correction, final confirmation, cancellation, restart, saved drafts, stale buttons, invalid input, and dates that become invalid while the user is away. Examine the handoff to the calculator only for the preservation and resumption of the chat draft.

Do not review widget screens, widget pricing, the wider request tracker, or CRM design. Check existing contact and submission handlers only where they are part of the chat booking path. Do not start or restart a bot, call Telegram, use real CRM data, or change application code during this review.

## Questions to test

* Does Back return to the expected screen during initial entry, field editing, service editing, and contact correction?
* Can a guest leave every edit screen without making a change?
* Do required questions depend on the selected services without copying unrelated dates or guest counts?
* Are saved answers retained when moving backward, changing services, pausing, and resuming?
* Do validation failures explain the next action without creating duplicate menus or replaying completed sections?
* Can an old button, repeated confirmation, expired contact prompt, or interrupted session produce an unintended transition or submission?
* Are labels and notices necessary, consistent, and specific to the current screen?

## Evidence and delivery

Use the current code and isolated temporary-database scenarios. Distinguish a deliberate return path from a navigation loop. Each confirmed finding must include the exact user action sequence, actual result, expected result, severity, and a minimal proposed correction. Static suspicions must remain marked as unverified until reproduced.

Initial static inspection suggests that Back during field editing may follow the initial questionnaire rather than return to the edit menu, and that service editing may lack a return action. These are investigation targets, not completed independent-review findings.

The deliverable is a file containing the transition map and a deduplicated list of findings. Implementation and live deployment are separate steps.
