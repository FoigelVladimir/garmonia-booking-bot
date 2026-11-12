# Comprehension review: chat booking

Mode: BRAINSTORM. Dimension throughout: UX & Developer Ergonomics.

## Files read

- `C:/Users/wasa/.codex/plugins/cache/egm/egm/0.1.1/agents/comprehension.md` (persona).
- `docs/chat_booking_review_brief.md`, all 33 lines.
- `application/simple_booking.py`, all 283 lines.
- `application/inquiries.py`, all 1572 lines.
- `telegram/handlers.py`, all 397 lines.
- `tests/test_simple_booking.py`, all 292 lines.
- `docs/SIMPLE_BOOKING.md`, all 42 lines.

No sibling reviewer reports were read. No production files were changed. This report is the only workspace output.

## Interpretation and transition map

The proposal is to make the existing `/simple` questionnaire context aware: initial entry should walk through required questions, whereas editing should provide short routes back to review while retaining previous answers. It also asks for safe recovery from interruption and old prompts.

Initial entry currently runs category -> bath date/time/hours/adults if selected -> cottage date/nights/guests if selected -> wishes -> contact entry -> review -> explicit submission. Initial Back follows that sequence in reverse and retains values. Review -> Change visit -> edit menu -> field sets `editing=True`; a valid answer then returns directly to review. Service editing sets `complete_missing` and collects missing answers. Calculator entry offers continue or pause; `/simple` reactivates a paused draft and offers resume/restart/cancel. Callback tokens protect ordinary stale transitions. A contact correction reuses the contact step and replaces its contact prompt kind, without recording a distinct navigation origin.

## Verification method

Used the existing `SimpleBookingTests` helpers from a stdin Python program with `-B`, constructing a fresh test instance per scenario and calling `setUp()`/`doCleanups()`. Each instance creates an isolated `TemporaryDirectory` SQLite database and `MemoryCRM`. No Worker, bot, Telegram transport, real CRM, compile command, commit, or push was invoked. The fixed harness clock was 2026-11-12 10:00 in the configured quote timezone. Findings below were reproduced through real handler calls and inspection of queued message payloads and draft rows; they are not live Telegram observations.

Shared exact bath-only setup S: `/simple` -> Only bath (`mode0`) -> `21.11.2026` -> `18:00` -> `4` -> `6` -> `Нужен чан` -> `Анна +79991234567`. This ends at the complete review card before submission.

## Findings

### C1 — Field-edit Back follows the initial questionnaire

Severity: Major. Verification: reproduced.

Trace: S -> Change visit (`edit`) -> hours (`edithours`) -> Back (`back`). Actual: the time question appears with current `18:00`, and `editing=True` remains set. Entering `19:00` changes time and returns to review with hours still 4. Expected: leave the hours edit without altering another field, returning to the edit menu or review. This is a wrong destination, not a claimed navigation loop.

References: `application/simple_booking.py:196-198`, `201-210`, `272-280`. The edit origin is set, but Back always uses the initial step list.

Minimal fix: when leaving a field edit, clear its edit context and return to its edit-menu origin; keep ordinary initial Back unchanged. Ergonomic requirement: every edit screen must have an explicit no-change exit whose label matches its destination.

### C2 — Service editing lacks a no-change exit

Severity: Major. Verification: reproduced by inspecting the emitted button payload.

Trace: S -> Change visit -> service (`editcategory`). Actual: the only buttons are the three service choices and Cancel; there is no Back or return-to-review button. Cancel cancels the entire draft, and selecting the same service is an implicit workaround requiring knowledge of the implementation. Expected: an explicit route back without selecting a service or cancelling the draft.

References: `application/simple_booking.py:93-94`, `105-107`, `196-198`, `211-217`.

Minimal fix: render a return action when category was entered from editing, while keeping the initial category screen free of redundant Back. Ergonomic requirement: distinguish first entry from service editing in navigation and show the current service in the latter.

### C3 — Contact-correction Back repeats wishes and loses accepted contacts

Severity: Major. Verification: reproduced.

Trace: S -> Change name/phone (the review card's second button, `i:<token>:edit_contact`) -> Back -> Skip. Actual: Back opens the wishes question with the old wish displayed; Skip then opens fresh name/phone entry, with both client fields absent from persisted draft values. Expected: abandoning contact correction should return to the complete review with the previous accepted name and phone retained. Skip deliberately cleared wishes in this trace; that clearing is not itself reported as a defect. The defect is the unrelated detour and loss of contacts before a replacement is supplied.

References: `application/inquiries.py:1329-1335` changes the prompt to `contact_details`; `application/simple_booking.py:204-210` only preserves `contact_confirm` data before revocation; `131-136` cannot recover the revoked details prompt later. Contact answers are written to prompt snapshots at `application/inquiries.py:403-408`, rather than immediately to draft values.

Minimal fix: persist the last accepted contacts independently of the current contact-input prompt, record contact-correction origin, and let Back restore review without replaying wishes. Ergonomic requirement: an incomplete replacement must not discard the accepted value.

### C4 — Pause/resume from a completed review asks for contacts again

Severity: Major. Verification: reproduced.

Trace: S -> `/start` -> Open calculator (`widget`) -> `/simple` -> Continue (`resume`). Actual: the resumed step is contact, but it asks for name and phone again; previously accepted `Анна` / `+79991234567` are absent from draft values. Wishes and visit answers remain. Expected: restore the complete review with accepted contacts, while revoking its old confirmation token.

References: `application/simple_booking.py:181-188` aborts contacts without first copying snapshot contacts into the draft; `131-136` can only recover still-live prompts. Documentation promises retained draft answers at `docs/SIMPLE_BOOKING.md:26`.

Minimal fix: persist accepted contacts before revoking prompts when pausing/resuming, or persist them when validated. Ergonomic requirement: revoke authorization separately from retaining user answers.

### C5 — Expired contact confirmation has no recovery instruction

Severity: Nit. Verification: reproduced.

Trace: S -> wait 86401 seconds in the isolated harness -> press the saved Submit button. Actual callback answer: `Подтверждение устарело.` with no recovery action. Send `Анна +79991234567` afterward: instead of accepting contacts, the bot displays the calculator handoff guard, asking whether to continue the booking or open the calculator. Expected: an expired simple-booking prompt should tell the guest to reopen `/simple` or offer a direct resume action; responding to an expired contact question should renew the appropriate chat step with a clear explanation.

References: `application/inquiries.py:1314-1315`, `331-341`; `application/simple_booking.py:230-232`; `telegram/handlers.py:192-195`; contact lifetime at `application/simple_booking.py:153-155`.

Minimal fix: add a simple-booking-aware recovery message/action when a contact prompt expires; route contact-step text with no live prompt to renewal rather than the generic calculator fallback. No unintended submission was observed in this trace.

## Scoped concept improvements and limits

Represent navigation origin explicitly for initial entry, field edit, service edit, and contact correction, instead of treating the current question as sufficient context. Keep validated answer storage separate from expiring submission prompts. Define a single no-change return action per edit screen, and make expired notices state a concrete recovery action. These are minimal chat-flow requirements; they do not require widget, pricing, or CRM redesign.

The valid one-field edit path and service-change missing-field strategy are coherent in the code and existing tests. Ordinary initial Back is a deliberate return path and is not reported as a loop. No new claim is made about every service combination, every past-date recovery, attachment handling, or all stale callback permutations: those were read statically or covered by existing test source, not independently reproduced in this bounded review. Root should independently reproduce the findings before deduplicating and accepting them.
