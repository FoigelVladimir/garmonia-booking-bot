# Codebase Details raw review

Mode: BRAINSTORM. Scope: `/simple` bath, cottage, combined navigation, editing, resume, contacts and confirmation. No application edits, bot startup, Telegram calls, real CRM access, commit or push.

## Files read

- Persona: `C:/Users/wasa/.codex/plugins/cache/egm/egm/0.1.1/agents/codebase_details.md` (entire).
- `docs/chat_booking_review_brief.md:1-33` (entire).
- `application/simple_booking.py:1-283` (entire).
- `application/inquiries.py`: contact/navigation sections 275-409, confirmation/submission 454-565, callback binding/contact correction 1299-1336; targeted search for simple/contact/trace/metric/logging across the file. Other tracker and CRM details excluded.
- `telegram/handlers.py`: entry and sync dispatch 1-112, 164-208; corresponding async dispatch 225-285, 338-390; targeted simple/contact/logging search. Widget internals excluded.
- `tests/test_simple_booking.py:1-292` (existing tests and isolated harness).
- `docs/SIMPLE_BOOKING.md:1-42` (entire).

## Verification method

Used `I:/Пет проект/ULTIMATIVE3000/.venv/Scripts/python.exe -B -` from the repository parent, importing `SimpleBookingTests`. Each scenario creates its own `TemporaryDirectory`, SQLite database, `MemoryCRM`, `Quotes`, `QuoteHandlers`, and `SimpleBooking`; calls `setUp`, exercises fake updates, and calls `doCleanups`. No worker was started and no external transport called. Clock: 2026-11-12 10:00 Moscow as in the fixture. Baseline complete bath: `/simple`, mode0, 21.11.2026, 18:00, 4 hours, 6 guests, wishes, Anna +79991234567. Combined additionally enters cottage 20.11.2026, 3 nights, 8 guests. All findings below are confirmed offline unless explicitly marked otherwise.

## Transition map

Initial mode0: category -> bath_day -> time -> hours -> guests -> note -> contact input -> confirmation.
Initial mode1: category -> cottage_day -> nights -> party -> note -> contact input -> confirmation.
Initial mode2: category -> bath_day -> time -> hours -> guests -> cottage_day -> nights -> party -> note -> contact input -> confirmation.

Ordinary Back selects the predecessor from the mode's questionnaire and preserves stored values (simple_booking.py:201-210). That is a deliberate back edge, not itself a loop. Confirmation -> edit -> field -> valid answer -> confirmation; service change -> missing required fields -> confirmation. `/simple` with a draft -> resume/new/cancel. Calculator handoff guard -> resume, or pause -> `/simple` -> resume. Contact confirmation -> edit_contact -> contact_details. Confirmation validates date/time again before submission (inquiries.py:512-525); successful submission marks draft submitted (559-560).

## Confirmed findings

### CD1 — Major: Back from a field edit changes edit target rather than leaving the edit

References: simple_booking.py:196-210, 271-280; brief:19-20; SIMPLE_BOOKING.md:26.

Exact trace: complete combined request using the fixture values -> confirmation -> `Изменить визит` (`edit`) -> hours (`edithours`) -> `Назад` (`back`). Actual stored step: `time`; values include `hours=4`, `time=18:00`, `editing=True`. Type `19:00`: stored step becomes `contact`, time changes to 19:00, hours remains 4. The independent test run printed these states successfully; its later button pretty-print hit a console Unicode encoding error, after both state assertions were already observable. Subsequent runs configured UTF-8.

Expected: exit hours editing to the edit menu or review without changing a different field. Minimal correction: track edit return destination and handle Back before the initial questionnaire predecessor logic; clear edit flags on exit. Verify with every field and all three service modes, including first date and note. Verification status: confirmed isolated SQLite reproduction; no correction implemented.

### CD2 — Major: Service editing has no way to leave without selecting a service or cancelling

References: simple_booking.py:93-107, 196-198, 202-203.

Exact trace: complete bath request -> confirmation -> `Изменить визит` -> service field (`editcategory`). Actual screen contains exactly three service choices and `Отменить`; there is no Back or return-to-review action. Stored step is category and editing=True. Expected: return to edit menu/review without selecting a service and without cancelling the request. Choosing the existing service can recover the review, but that hidden workaround does not satisfy an exit action. Minimal correction: render a return action specifically for category editing while retaining no Back on initial category entry. Verification status: confirmed rendered buttons and DB state in isolated SQLite; no correction implemented.

### CD3 — Major: Back from contact correction loses previously supplied contacts

References: inquiries.py:1329-1335; simple_booking.py:131-136, 204-210; inquiries.py:301-306.

Exact trace: complete bath request -> final confirmation showing Anna/+79991234567 -> `Изменить имя/телефон` (second confirmation button, i:<token>:edit_contact) -> `Назад` -> re-enter wishes (`Same wishes`). Actual step returns to contact and asks for name/phone again; simple_bookings values have neither client_name nor client_phone. Old contact details remain only in a now-expired prompt. Back only copies from a contact_confirm prompt, while edit_contact has already changed it to contact_details. Expected: abandoning correction retains the existing valid contacts and returns to review, or at minimum subsequent review reuses them. Minimal correction: persist accepted contacts into the chat draft, and give contact correction its own return destination; if copying a snapshot on exit, include the matching contact_details prompt before invalidation. Verification status: confirmed separate isolated SQLite reproduction. Wishes replacement was intentional in this trace; the finding concerns only loss of contacts.

### CD4 — Nit: Expired contact input routes to calculator-choice warning without explaining expiration

References: inquiries.py:333-341; handlers.py:192-195 and async 369-372; simple_booking.py:162-169.

Exact trace: complete bath request -> final confirmation -> advance fake clock by 86,401 seconds -> send `Maria +79991234568`. Actual latest message: `Запись ещё не завершена. Продолжить её или открыть калькулятор?`, with Continue/Open calculator buttons. Draft remains on contact. Expected: explain that contact confirmation expired and offer resuming the chat request directly; the text was supplied as contact correction, not a calculator request. Minimal correction: explicitly handle an active chat draft whose contact prompt expired before falling through to generic calculator routing, and re-create the contact/review prompt with a brief expiry notice. Verification status: confirmed isolated SQLite reproduction. This is recoverable and is not classified as a loop or unintended submission.

## Persona concept improvements: observability and operational debuggability

These are scoped design improvements, not independently reproduced production incidents or claims that a global monitoring platform is absent.

- Major — Dimension: Observability & Operational SRE Debuggability. The inspected navigation methods persist only the latest step/data/version (simple_booking.py:47-50); no transition event is emitted by callback/answer paths. After CD1 or CD3 the current row alone cannot establish which visible button caused the detour or contact loss. Require a small structured navigation event for accepted transitions and rejected stale callbacks: draft correlation identifier, update ID, previous/next step, action, mode, version, status, and outcome/rejection reason. Do not log name, phone, wishes, raw messages, or callback bearer tokens. An opaque draft correlation identifier should differ from the callback token. Verification: static code inspection only; no telemetry backend/infrastructure audit requested.
- Nit — Dimension: Observability & Operational SRE Debuggability. Resuming contact after expiry and invalid date/time recovery have different causes but no explicit reason code at this boundary (simple_booking.py:112-160; inquiries.py:512-525). Require bounded reason values such as contact_prompt_expired, visit_day_expired, visit_time_expired, resumed, and stale_callback, and a privacy-safe count by action/reason. This lets an incident reviewer distinguish normal Back, expiry recovery and abandonment without treating deliberate back edges as loops. Verification: static requirement proposal; no production incident reproduced.

No generic distributed tracing system is required by this review. Existing transaction/update identifiers can correlate the local state transition with queued outbound messages; broader tracing is outside scope.
