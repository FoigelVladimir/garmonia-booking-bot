# Skeptical Architect-Brainstormer review

Mode: BRAINSTORM. Scope: `/simple` chat navigation and copy only. No production changes, bot startup, network delivery, or real CRM operations. No sibling reports read.

## Files read

- Persona: `C:/Users/wasa/.codex/plugins/cache/egm/egm/0.1.1/agents/zoom_out.md`.
- `docs/chat_booking_review_brief.md` (entire brief).
- `application/simple_booking.py` (entire file).
- `application/inquiries.py` (contact handling, callback routing, submission, date parsing; broad read output was truncated, targeted relevant sections read separately).
- `telegram/handlers.py` (synchronous entry and callback routing and beginning of equivalent async routing).
- `tests/test_simple_booking.py` (entire file).
- `docs/SIMPLE_BOOKING.md` (entire file).

## Verification method

Reused `SimpleBookingTests.setUp`, `fill`, `update`, `click`, `messages`, and `doCleanups` through inline Python using `I:/Пет проект/ULTIMATIVE3000/.venv/Scripts/python.exe -B`. Each trace creates its own TemporaryDirectory SQLite database and MemoryCRM. Updates invoke handlers in process; no worker or transport sends were invoked. Fixed test clock: 12 November 2026, 10:00 Moscow time. Root should independently reproduce.

The common bath-only completion prefix is `/simple` → Only bath (`mode0`) → `21.11.2026` → `18:00` → `4` hours → `6` adults → `Нужен чан` → `Анна +79991234567`. This reaches final review without submitting.

## Findings

### Z1 — Major: resuming final review discards already entered contacts

**Dimension:** Contrarian / YAGNI & Code Minimization.

**Trace A:** Common prefix → `/simple` → Continue (`resume`).

**Trace B:** Common prefix → `/start` → Open calculator (`widget`) → `/simple` → Continue (`resume`).

**Actual, reproduced:** Both end at step `contact` displaying “Напишите имя и телефон одним сообщением. Например: Анна +79991234567.” instead of final review with Anna's previously supplied contacts. Other visit answers remain. The pause itself is intentional; loss of contacts is the issue.

**Expected:** Resume the saved review with existing contacts and a fresh confirmation action, preserving completed answers.

**Evidence:** `application/simple_booking.py:181-188` expires the only contact snapshot before resume; `application/simple_booking.py:131-135` can recover contacts only from an unexpired prompt. Initial contact parsing stores contacts in the inquiry snapshot (`application/inquiries.py:403-408`), while the draft is not updated there. `application/simple_booking.py:189-194` already demonstrates copying contacts into the draft before invalidating the prompt on visit editing.

**Minimal correction / reuse:** Persist validated contacts into the matching simple draft when they are accepted, or reuse the existing snapshot-to-draft capture before aborting on resume/pause. Keep fresh confirmation tokens; do not build a second contact workflow.

**Verification status:** Both traces reproduced in isolated temporary databases.

### Z2 — Major: Back from a field edit opens a different completed question

**Dimension:** Contrarian / YAGNI & Code Minimization.

**Trace:** Common prefix → Change visit (`edit`) → hours (`edithours`) → Back.

**Actual, reproduced:** Step becomes `time`, asks for bath start time, and displays saved `18:00`. Entering `19:00` immediately returns to review with time changed and hours still 4. The `editing` flag remains set while Back moves along the initial-entry sequence. This is a wrong destination, not an infinite loop.

**Expected:** Back abandons the current field edit and returns to the edit menu without changing an answer.

**Evidence:** `application/simple_booking.py:196-198` sets the edit flag; `application/simple_booking.py:201-210` selects the previous questionnaire step without checking that flag; `application/simple_booking.py:272-273` subsequently interprets the next answer as completion of an edit.

**Minimal correction / reuse:** Route Back to `edit` and clear field-edit intent when the current question was entered through the edit menu. Preserve the existing sequential Back behavior for initial entry.

**Verification status:** Reproduced in isolated temporary database, including the follow-up time change.

### Z3 — Major: leaving contact correction loses the original contact values

**Dimension:** Contrarian / YAGNI & Code Minimization.

**Trace:** Common prefix → Change name/phone (`i:<token>:edit_contact`) → Back → Skip wishes.

**Actual, reproduced:** Back goes to `note`; Skip returns to `contact` and asks for name and phone from scratch. The previously valid contact is no longer available, although no replacement contact was entered. Back from correction also follows initial-entry navigation instead of returning to the review from which correction was opened.

**Expected:** Back cancels contact correction and restores final review with the original contact; it should not require rewriting wishes or contacts.

**Evidence:** `application/inquiries.py:1329-1335` mutates the prompt kind from `contact_confirm` to `contact_details`. Back captures only `contact_confirm` (`application/simple_booking.py:204-208`), expires contact input, then goes from contact to note. `contact()` cannot recover an expired snapshot (`application/simple_booking.py:131-136`).

**Minimal correction / reuse:** Preserve accepted contacts in the simple draft (same underlying fix as Z1), and retain a small explicit correction-return context so Back returns to review. Continue using existing contact validation and confirmation.

**Verification status:** Reproduced in isolated temporary database. Treat lost contacts as the same persistence family as Z1, with a separate correction-navigation case for acceptance coverage.

### Z4 — Major, static: service edit has no way to leave without choosing a service

**Dimension:** Contrarian / YAGNI & Code Minimization.

**Trace to reproduce:** Common prefix → Change visit → service/category (`editcategory`). Inspect available actions.

**Actual from code:** `render()` supplies the three category choices plus Cancel; it suppresses Back for every `category` screen. This suppression is appropriate on the first entry screen but also applies when editing a completed request. Choosing the existing category can return to review, but that is an undisclosed workaround, not a visible return action. Cancel abandons the entire draft.

**Expected:** A return-to-edit-menu action while selecting service in edit context.

**Evidence:** `application/simple_booking.py:93-94,105-107,196-198,211-217`.

**Minimal correction / reuse:** Render a context-sensitive Back/return action when category was entered through editing; reuse Z2's edit return handling. Keep first-entry category unchanged.

**Verification status:** Static, unverified at runtime in this bounded pass. Do not promote to confirmed until reproduced.

## Transition map and scoped concept improvements

- Initial bath: category → bath date → time → hours → adults → wishes → contacts → review → explicit submit.
- Initial cottage: category → cottage arrival → nights → guests → wishes → contacts → review → explicit submit.
- Combined: bath questions → independent cottage questions → shared wishes and contacts. Existing `steps()` is the reusable service-dependent order; no new questionnaire engine is justified.
- Normal initial-entry Back deliberately goes to the preceding question and retains answers. This is useful navigation, not a loop.
- Edit menu → selected field → successful value → review already exists. Add an equally explicit no-change return; do not make users replay initial entry to abandon an edit.
- Category edit already collects only missing fields through `complete_missing`; retain that reuse.
- Calculator handoff already offers continue/pause and persists visit values. Correct contact persistence at this existing boundary.
- Existing version/token checks reject stale simple callbacks (`simple_booking.py:172-175`); existing one-use inquiry prompts support final confirmation. No replacement callback protocol is needed.

Expired prompts and dates were inspected in code but not independently reproduced in this bounded pass. Date revalidation exists in `contact()` and `finalize_inquiry()`; no new confirmed finding is claimed for expiration. A focused follow-up should distinguish expected stale-button rejection from recovery that unnecessarily repeats contact entry. Keep this as a verification task rather than a generic architecture expansion.
