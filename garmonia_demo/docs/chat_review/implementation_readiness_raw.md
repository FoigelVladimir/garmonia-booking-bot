# Implementation readiness review — `/simple` chat booking

Mode: BRAINSTORM. Review is bounded to guest navigation, copy, and compatibility of saved chat drafts.

Verification: static inspection only. No scenarios were executed, so the findings below are **unverified candidates**, not reproduced defects. No production edits, bot startup, Telegram calls, commits, or pushes occurred. This report is returned to the orchestrator for saving because the reviewer persona requires read-only operation.

Collector note: this report was returned by the fresh-context implementation-readiness reviewer and saved by the synthesizer. The assigned exact persona was `C:/Users/wasa/.codex/plugins/cache/egm/egm/0.1.1/agents/implementation_readiness.md`; the reviewer explicitly reported that its read-only mandate prevented writing its own artifact.

## Files read

Paths relative to `I:/Пет проект/ULTIMATIVE3000/garmonia_demo`:

- `docs/chat_booking_review_brief.md`: complete.
- `application/simple_booking.py`: complete, lines 1–283.
- `application/inquiries.py`: scoped inspection of lines 266–615 and 1299–1342, including contact binding, reply dispatch, contact correction, confirmation, and submission validation.
- `telegram/handlers.py`: command and callback dispatch, synchronous and asynchronous paths; relevant lines 18–105, 161–195, 237–275, and 335–372.
- `tests/test_simple_booking.py`: complete, lines 1–292.
- `docs/SIMPLE_BOOKING.md`: complete.

No sibling reviewer reports were read.

## Relevant transition map

Initial entry:

`category → bath fields when selected → cottage fields when selected → note → contact details → confirmation → submitted`

Ordinary Back follows the previous field in the selected service questionnaire. That deliberate return is not itself a loop.

Completed request editing:

`confirmation → edit menu → selected field → valid answer → confirmation`

Service editing:

`confirmation → edit menu → category → selected service → missing fields only → confirmation`

Pause/resume:

`active step → calculator guard → widget → paused → /simple → resume chooser → resume → saved step`

Contacts are primarily stored in `inquiry_prompts`; copying them into `simple_bookings.data` occurs on certain navigation paths rather than immediately after every accepted contact answer.

## Candidate findings

### IR-1 — Major: resume can discard accepted contact details

**Verification:** Unverified; static candidate.

**Exact trace:**

1. `/simple`.
2. Choose `Только баня`.
3. Enter `21.11.2026`, `18:00`, `4`, `6`.
4. Skip wishes.
5. Enter `Анна +79991234567`.
6. At the confirmation card, enter `/simple`.
7. Press `Продолжить`.

**Apparent actual result:** The confirmation prompt containing the accepted contacts is expired before `contact()` can recover those contacts. The guest is asked for name and phone again.

A second trace is confirmation → `/start` → `Открыть калькулятор` → `/simple` → `Продолжить`; pausing also expires the prompt before persisting its accepted contacts.

**Expected:** The current confirmation card should be rebuilt with the accepted name and phone, unless the guest explicitly starts over or cancels.

**Evidence:**

- `simple_booking.py:187–188`: resume aborts contact input before rendering.
- `simple_booking.py:131–135`: contact recovery reads only unexpired prompts.
- `simple_booking.py:181–184`: widget pause aborts contact input.
- `inquiries.py:403–408`: accepted contacts are placed in the prompt snapshot.
- `simple_booking.py:190–194` and `204–208`: edit/Back explicitly copy contacts, showing preservation is currently path dependent.

**Minimal fix:** Persist accepted simple-flow contacts in the draft when they are validated, or copy the current prompt snapshot into the draft before revoking it on resume/pause.

**Scoped acceptance:** Reproduce both traces with a temporary database, reopen the repository between pause and resume, and assert the same contacts appear without re-entry. Old confirmation callbacks must remain unusable.

### IR-2 — Major: Back during field editing changes the navigation context

**Verification:** Unverified; static candidate.

**Exact trace:**

1. Complete the bath-only trace above through confirmation.
2. Press `Изменить визит`.
3. Select the duration field.
4. Press `Назад`.

**Apparent actual result:** The guest reaches the initial questionnaire’s time question, rather than the edit menu. The persisted `editing` flag remains set. Entering a time then sends the guest directly to confirmation, treating that different field as the edited field.

**Expected:** Back from a field opened through the edit menu should return to that menu without changing values. Initial-entry Back should continue to follow questionnaire order.

**Evidence:**

- `simple_booking.py:196–198`: selected field sets `values.editing`.
- `simple_booking.py:201–210`: Back ignores the editing context.
- `simple_booking.py:272–273`: the next accepted field answer consumes the flag and returns to contact.

**Minimal fix:** Give edit screens an explicit return destination. Clear or preserve edit context consistently when leaving a field without submitting a value.

**Scoped acceptance:** For every editable field in all three service modes, Back returns to the edit menu, preserves all answers, and does not make the next unrelated answer behave like an edit submission.

### IR-3 — Major: service editing has no exit without selecting a service

**Verification:** Unverified; static candidate.

**Exact trace:**

1. Complete a request through confirmation.
2. Press `Изменить визит`.
3. Select `Что хотите забронировать`.
4. Decide to keep the request unchanged.

**Apparent actual result:** The category screen contains three service choices and `Отменить`. It has no route back to the edit menu or review. `Отменить` cancels the whole draft.

**Expected:** A guest can leave service editing without changing the service or cancelling the request.

**Evidence:**

- `simple_booking.py:93–94`: category choices.
- `simple_booking.py:105–107`: category omits Back regardless of entry context.
- `simple_booking.py:181–185`: cancel ends the draft.
- `tests/test_simple_booking.py:256–265`: the first-screen button assertion covers initial entry, not the distinct edit context.

**Minimal fix:** Show a return action when category was entered through editing; keep the initial category screen’s existing navigation.

**Scoped acceptance:** Initial category retains its current four buttons. Edited category provides a return to edit/review that preserves service and all answers.

### IR-4 — Major: contact correction Back cannot directly abandon correction

**Verification:** Unverified; static candidate.

**Exact trace:**

1. Complete a request through confirmation.
2. Press `Изменить имя/телефон`.
3. Press `Назад`.

**Apparent actual result:** Back takes the guest to wishes, rather than restoring the confirmation card. On the first confirmation, accepted contacts may also be lost: the correction changes the prompt kind to `contact_details`, while Back copies contacts only from `contact_confirm` before expiring the prompt.

**Expected:** Back from contact correction restores the review with the previous valid contacts and no changed visit answers.

**Evidence:**

- `inquiries.py:1329–1335`: correction changes prompt kind and provides ordinary simple navigation.
- `inquiries.py:294–298`: that navigation has no correction-specific return action.
- `simple_booking.py:204–210`: contact copying filters for `contact_confirm`, then follows ordinary questionnaire order.

**Minimal fix:** Preserve the prior accepted contacts independently of the active correction prompt and provide a correction-specific return to review.

**Scoped acceptance:** Test correction → Back both before and after a previous visit edit, and after invalid contact input. All cases must restore the same prior contacts without replaying wishes.

### IR-5 — Major: repairing an expired saved date replays completed questions

**Verification:** Unverified; static candidate.

**Exact trace:**

1. Prepare a bath-only confirmation for a valid future date.
2. Advance the test clock beyond that date.
3. Resume the draft.
4. Enter a valid replacement date.
5. Enter a valid time.

**Apparent actual result:** Date validation routes to `bath_day`, but repair has no return context. The replacement date proceeds through time, duration, guests, and wishes despite those latter answers already being saved. For an expired cottage date, nights, party size, and wishes are similarly replayed.

**Expected:** Repair only the invalid date and any dependent invalid time, then return to review while retaining valid completed fields.

**Evidence:**

- `simple_booking.py:118–129`: expiry repair changes only `step`.
- `simple_booking.py:271–280`: ordinary answer progression follows the initial questionnaire when no editing or completion context exists.
- `tests/test_simple_booking.py:212–221`: existing expiry coverage checks redirection and blocked submission, but not the completion path after repair.

**Minimal fix:** Add a narrowly defined repair destination or choose the next invalid/missing required field after each repaired value.

**Scoped acceptance:** Expired bath date, expired bath time, expired cottage date, and combined requests return to review after required repairs, preserving valid hours, guest counts, nights, contacts, and wishes.

## Compatibility requirements for implementing these corrections

The persisted draft JSON already contains `editing` and `complete_missing`. Navigation corrections must account for drafts saved by the current implementation.

- Treat absent new context fields as legacy initial-entry state; do not require guests to restart.
- Normalize contradictory or leftover context when entering review, resuming, cancelling an edit, or switching services.
- Keep token/version revocation intact when adding return actions.
- Preserve contacts before revoking their prompt; revocation must still invalidate submission callbacks.
- Exercise upgrade behavior against persisted drafts at a normal field, an edited field, missing-service fields, contact correction, and paused confirmation.

These requirements concern existing saved chat state; a database schema migration is not established as necessary by this inspection.

## Scoped concept improvements

Add the following explicit behavior to the working concept:

1. Back has a destination determined by how the screen was entered: initial entry, visit editing, contact correction, or expiry repair.
2. Every edit screen supports leaving without changing a value.
3. Accepted contact details belong to the saved draft and survive prompt expiry or revocation.
4. Repairing stale dates asks only for invalid or dependent answers.
5. Persisted navigation context must remain resumable across an application update.

No blocker was established by execution. The five candidates require independent temporary-database reproduction before being promoted to confirmed findings.
