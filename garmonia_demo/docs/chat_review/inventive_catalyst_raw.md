# Inventive Catalyst review — `/simple`

Report returned to orchestrator rather than written: the required persona explicitly mandates a strictly read-only review and prohibits workspace writes.

Collector note: the synthesizer saved the following returned reviewer report; no findings were changed.

## Scope and verification

Files read:

- `docs/chat_booking_review_brief.md`
- `application/simple_booking.py` — entire file, lines 1–283
- `application/inquiries.py` — initial full-file read, followed by focused readable inspection of contact handling, lines 260–410, 450–570, and 1299–1350
- `telegram/handlers.py` — entire file, lines 1–397
- `tests/test_simple_booking.py` — entire file, lines 1–292
- `docs/SIMPLE_BOOKING.md`
- Required persona: `C:/Users/wasa/.codex/plugins/cache/egm/egm/0.1.1/agents/inventive_catalyst.md`

No sibling reports read. No runtime reproduction, database creation, bot startup, Telegram calls, production edits, commits, or pushes. **All findings below are static candidates, unverified at runtime.** “Actual” describes the result predicted by the inspected branches.

## Transition map

Initial sequences:

- Bath: category → bath date → time → hours → bath guests → wishes → contacts → review → explicit send.
- Cottage: category → check-in → nights → cottage guests → wishes → contacts → review → explicit send.
- Combined: bath sequence → cottage sequence → wishes → contacts → review.
- Initial Back selects the preceding element of the service-specific sequence and retains saved values.
- Review → Edit visit → edit menu → field.
- A valid edited field goes directly to review.
- Edit service → category → newly required missing fields → review.
- `/simple` with a draft → Continue / Start again / Cancel.
- Calculator entry with an active draft → Continue booking / Open calculator; the latter pauses the draft.
- `/simple` recognizes paused drafts and offers continuation.
- Contact correction changes the shared inquiry prompt from confirmation to contact input.
- Simple buttons validate draft token and version; inquiry confirmation buttons validate a separate prompt token and expiry.
- Contact rendering and final submission revalidate visit dates/time.

These deliberate Back and review paths are not navigation loops.

## Static finding candidates

### IC-1 — Field-edit Back follows the initial questionnaire

**Severity:** Major  
**Verification:** Static; runtime unverified.

**Trace:** Complete bath-only request with `21.11.2026`, `18:00`, `4`, `6`, wishes, and `Анна +79991234567` → review → “Изменить визит” → hours → “Назад”.

**Predicted actual:** Time input appears. The `editing` flag remains set. Entering a time now edits that preceding field and returns to review.

**Expected:** Leave hours editing without changing anything and return to the edit menu or review. Preserve ordinary predecessor navigation during initial entry.

**References:** `application/simple_booking.py:196–198`, `201–210`, `271–280`.

**Minimal correction:** Give an edit screen an explicit return destination. On Back while editing, clear the editing marker and return to the edit menu. Keep the existing initial-entry Back rule.

### IC-2 — Service editing has no non-destructive exit

**Severity:** Major  
**Verification:** Static; runtime unverified.

**Trace:** Complete any request → review → “Изменить визит” → service category → decide to keep the current service.

**Predicted actual:** The category screen offers only the three service choices and Cancel. There is no return action. The user must choose a service again or cancel the whole request.

**Expected:** Return to the edit menu or review without selecting a service or discarding the draft.

**References:** `application/simple_booking.py:93–107`, `196–198`, `211–217`.

**Minimal correction:** Render “Вернуться к изменениям” or “Вернуться к проверке” when category is entered from editing. Resolve its callback using edit context; retain the clean first-entry category screen.

### IC-3 — Continuing or pausing at review may discard entered contacts

**Severity:** Major  
**Verification:** Static; runtime unverified. Reproduce both variants independently.

**Trace A:** Complete bath-only request through review with `Анна +79991234567` → `/simple` → Continue.

**Trace B:** Complete request through review → `/start` → Open calculator → `/simple` → Continue.

**Predicted actual:** Name and phone are requested again. Initial contact parsing stores them in the inquiry snapshot, not immediately in the simple draft. Continue expires that snapshot before `contact()` attempts to recover contacts. Pausing also expires the prompt without copying its contacts into the draft.

**Expected:** Preserve valid entered contacts through continuation and calculator handoff; show review again if the visit remains valid.

**References:**

- Contacts written to inquiry snapshot: `application/inquiries.py:403–408`.
- Recovery only from unexpired prompts: `application/simple_booking.py:131–135`.
- Pause expires prompt before saving draft: `181–184`.
- Continue expires prompt before rendering: `187–188`, `222–223`.
- Edit and Back already contain contact-copy logic: `189–194`, `204–208`.

**Minimal correction:** Before expiring a current simple contact prompt, copy its validated contacts into the matching simple draft. Reuse one narrow helper for Continue, pause, and other transitions that preserve the request.

### IC-4 — Contact-correction Back reopens wishes instead of leaving correction

**Severity:** Major  
**Verification:** Static; runtime unverified.

**Trace:** Complete request → review → “Изменить имя/телефон” → “Назад”.

**Predicted actual:** Wishes input appears. The draft still says its step is `contact`, so the shared Back handler selects `note`. Additionally, the contact-copy query accepts only `contact_confirm`, while correction has changed that prompt to `contact_details`. If contacts were never copied into the draft, this route may also lose their reusable values.

**Expected:** Cancel contact correction and return to review with the previous contacts intact.

**References:** `application/inquiries.py:1329–1335`; `application/simple_booking.py:201–210`; `application/inquiries.py:294–298`.

**Minimal correction:** Track contact correction separately from initial contact entry and make its Back action restore review. Preserve the last validated contacts before changing the prompt kind.

### IC-5 — `/simple` decision screen does not retire the preceding Send button

**Severity:** Major  
**Verification:** Static; runtime unverified. Product intent should be resolved explicitly.

**Trace:** Complete request through review → `/simple` → leave Continue / Start again / Cancel unanswered → press Send on the preceding review message.

**Predicted actual:** The request can still submit. `/simple` increments the simple draft version, invalidating its own old navigation buttons, but leaves the independent inquiry confirmation token unexpired. Finalization does not check that the draft is currently awaiting the restart/continue decision.

**Expected:** Once the latest screen asks whether to continue or restart, an earlier Send should request continuation/review rather than submit behind that decision. Alternatively, retaining Send must be an explicit accepted behavior.

**References:** `application/simple_booking.py:63–70`; `application/inquiries.py:1305–1315`, `1324–1328`, `494–525`, `559–560`.

**Minimal correction:** Preserve the confirmation contacts, then retire the old confirmation when presenting the continuation decision. Continue can recreate review using those saved contacts.

## Inventive interpretation

The inspected flow contains concrete contextual coupling; no distributed architecture is warranted.

### Contradiction A — Reuse one questionnaire versus provide predictable editing

**Severity:** Major  
**Dimension:** Contradiction Elimination & Inventive Transforms.

**Contradiction:** Reducing navigation implementation duplication versus giving initial entry, field editing, service editing, and contact correction different return destinations.

**Resolution pattern — Segmentation:** Separate navigation context from the field being displayed. A small persisted context such as initial entry / visit edit / service completion / contact correction can choose Back and successful-answer destinations.

**Secondary trade-offs:** A few more persisted states and transition cases; compatibility handling for existing drafts. Avoid an unrestricted navigation stack unless necessary.

**IFR:** Each field validator remains shared, while every visible Back action exits to the screen that opened that task.

### Contradiction B — Retire stale prompts versus preserve valid answers

**Severity:** Major  
**Dimension:** Contradiction Elimination & Inventive Transforms.

**Contradiction:** Aggressively expiring prompts improves stale-button safety but currently risks deleting the only recoverable copy of contacts.

**Resolution pattern — Extraction / Taking Out:** Keep validated contact answers in the durable simple draft; treat inquiry prompts as temporary interaction capabilities. A small extraction helper can implement this without new infrastructure.

**Secondary trade-offs:** Contact values exist in two representations unless ownership is made explicit. Snapshot creation must consistently use the authoritative draft.

**IFR:** Expiring or replacing a message invalidates its actions without erasing an answer.

### Contradiction C — Independent token protection versus one coherent current screen

**Severity:** Major  
**Dimension:** Contradiction Elimination & Inventive Transforms.

**Contradiction:** Reusing independently protected inquiry buttons avoids duplicate submission machinery, but their lifetime can diverge from the simple flow’s current decision.

**Resolution pattern — Intermediary:** Use one narrow local transition helper to preserve answers, retire old contact capabilities, save the destination, and render it. Keep existing submission machinery.

**Secondary trade-offs:** Adds a shared coordination point; transition ordering needs focused regression coverage.

**IFR:** A new decision screen consistently supersedes earlier actions while keeping the request’s completed answers.

## Minimal concept improvements

1. Specify return destinations for each context rather than adding more generic Back buttons.
2. Preserve contact answers before every prompt retirement that keeps the draft.
3. Make the continuation decision supersede the preceding review capability.
4. Replace generated edit labels with short field names. Current `LABELS[s].split('?')[0]` retains full instructional paragraphs for date and wishes fields (`application/simple_booking.py:103`), making edit navigation unnecessarily verbose. This is a **Nit**, statically observed.
5. On expired confirmation, include the recovery action `/simple`; current feedback only says “Подтверждение устарело” (`application/inquiries.py:1314–1315`). This is a **Nit**, statically observed.

Recommended reproduction priority: IC-3, IC-4, IC-1, IC-2, then IC-5. Existing tests cover successful edits and category completion, but do not establish these abort-edit and contact-preservation paths.
