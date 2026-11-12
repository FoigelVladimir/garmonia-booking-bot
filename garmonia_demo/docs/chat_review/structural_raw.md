# Structural review: chat booking action hierarchy

Mode: BRAINSTORM. Scope: `/simple` screen hierarchy, navigation and context preservation. All findings below are **static, unverified at runtime**. No bot, Telegram, CRM transport or runtime database was used. Deliberate initial-entry Back paths are not classified as loops.

## Files read

- Persona: `C:/Users/wasa/.codex/plugins/cache/egm/egm/0.1.1/agents/structural.md` (complete).
- `docs/chat_booking_review_brief.md` (complete).
- `application/simple_booking.py` (complete, lines 1–283).
- `application/inquiries.py` (relevant sections: lines 1–220, 260–410, 454–565, 1290–1345; contact/prompt references searched throughout).
- `telegram/handlers.py` (synchronous and asynchronous `/simple`, command, callback and reply routing, lines 1–205 and 217–378).
- `tests/test_simple_booking.py` (complete, lines 1–292).
- `docs/SIMPLE_BOOKING.md` (complete).

No sibling reviewer reports were read. Production files were not edited; this report is the only output.

## Screen/action map

Initial bath: category → bath date → time → hours → adult guests → wishes → contact input → full review → explicit submission.

Initial cottage: category → arrival date → nights → cottage guests → wishes → contact input → full review → explicit submission.

Combined: category → all bath questions → all cottage questions → wishes → contact input → full review. Dates and guest counts are independent. Initial Back follows the previous item in this sequence and retains values (`simple_booking.py:81–84, 201–210`).

Full review offers submit, contact correction, visit editing, Back and Cancel (`inquiries.py:472–482`). Visit editing opens a field menu; a successful individual answer returns to review (`simple_booking.py:189–198, 271–274`). Service editing changes the service and fills missing answers (`simple_booking.py:211–217, 274–277`).

`/simple` on an existing draft displays Continue / Start again / Cancel. Calculator entry shows Continue booking / Open calculator; the latter pauses and invalidates contact input. `/simple` can reactivate that draft (`simple_booking.py:63–79, 162–188`). Old simple buttons return a `/simple` recovery instruction (`simple_booking.py:172–175`).

## Findings requiring reproduction

### S1 — Major: Back from a field edit escapes into the initial questionnaire

**Trace:** Complete bath entry and contacts → «Изменить визит» → hours field → «Назад».

**Actual predicted from code:** Hours edit has `editing=True`, but Back computes the previous questionnaire step, time. The edit context remains set. The guest cannot directly abandon this edit for the field menu; entering a time now changes a different field and immediately returns to review. Repeated Back can traverse more unrelated initial questions.

**Expected:** Back from an individual edit returns to the edit menu with all existing answers retained and no field changed.

**Evidence:** `application/simple_booking.py:103–107, 196–198, 201–210, 271–274`. Tests cover successful hours edits (`tests/test_simple_booking.py:149–165`), but do not cover abandoning them.

**Minimal fix:** Model an explicit edit return destination; consume it on Back before applying the questionnaire predecessor rule, clearing transient edit state. Use the same destination for all field editors.

**Maintainability requirement:** Initial-entry ordering must not also define edit cancellation. One predecessor list cannot encode both screen hierarchies.

### S2 — Major: Service editing has no non-destructive exit

**Trace:** Complete any request → «Изменить визит» → service/category field → decide to keep current service.

**Actual predicted from code:** The category screen displays three services plus Cancel. Back is omitted for every category screen, including editing. The guest must select a service (even the current one), cancel the whole request or use a command to escape.

**Expected:** Category editing offers a return to the field menu without selecting a service; initial category still needs no Back.

**Evidence:** `application/simple_booking.py:93–107, 196–198, 211–217`. The existing first-screen test verifies four buttons only for initial entry (`tests/test_simple_booking.py:256–265`); service-edit tests only accept a new service (`201–210`).

**Minimal fix:** Render a return action when category was entered from editing, using the explicit destination from S1.

**Maintainability requirement:** Category entry and category edit are distinct contexts despite sharing selection content.

### S3 — Major: Contact correction Back returns to wishes, not the review it came from

**Trace:** Complete request → full review → «Изменить имя/телефон» → «Назад» without entering replacement contact details.

**Actual predicted from code:** Contact correction keeps `simple_bookings.step='contact'`. Its Back callback follows the questionnaire predecessor to wishes. Unlike a live `contact_confirm`, the prompt is now `contact_details`, so the Back handler does not copy its contact values before expiring it. During the first contact correction, the accepted contacts may exist only in that prompt snapshot; skipping/re-entering wishes can therefore ask for contacts again.

**Expected:** Back abandons contact correction and restores the same full review, keeping the previously accepted name and phone.

**Evidence:** `application/inquiries.py:294–298, 403–408, 1329–1335`; `application/simple_booking.py:131–136, 189–210`. The Back copy query specifically accepts `contact_confirm`, while correction changes its kind to `contact_details`.

**Minimal fix:** Give correction an explicit return-to-review action and preserve the accepted contacts before invalidating its prompt. Keep draft contacts authoritative or copy snapshots consistently for both kinds.

**Maintainability requirement:** Contact entry and correction need separate return contexts and a single defined owner for accepted contact data.

### S4 — Major: Expired visit repair resumes the questionnaire and can repeat completed sections

**Trace:** Finish bath request for a future date/time → leave review until that time passes while contact prompt remains valid → press Submit → enter a future replacement time.

**Actual predicted from code:** Submission correctly blocks the past visit and routes to time. The repair step does not set an edit/repair return context, so accepting the replacement time proceeds to hours, guests and wishes again. The expiry handler aborts the contact prompt before `contact()` can copy its name/phone, so a first-time review can lose reusable accepted contacts too.

**Expected:** Ask only for invalid date/time dependencies, retain accepted contacts and all valid completed answers, then return to review. Revalidating a dependent time after changing a date is purposeful and should remain.

**Evidence:** `application/inquiries.py:512–525`; `application/simple_booking.py:118–136, 271–282`. Existing expiration coverage asserts only the initial reroute and zero submissions (`tests/test_simple_booking.py:212–221`), not the repair continuation.

**Minimal fix:** Preserve accepted contacts before revocation and enter a bounded repair mode that returns to review after required date/time validation.

**Maintainability requirement:** Represent why a field is active (initial, edit, missing-service-data, expiry repair), rather than accumulating unrelated booleans in the answer payload.

### S5 — Nit: Expired contact prompts do not give a specific recovery destination

**Trace A:** Reach full review → let its contact prompt expire → press Submit or contact correction.

**Actual predicted:** Only «Подтверждение устарело.» is returned, with no recovery action (`inquiries.py:1307–1315`).

**Trace B:** Reach contact input → let prompt expire → type a valid name and phone.

**Actual predicted:** Simple reply declines contact text; contact lookup finds no valid prompt; general routing enters the calculator guard and asks whether to continue booking or open the calculator. The typed contact is not consumed (`simple_booking.py:226–232`; `inquiries.py:315–341`; `handlers.py:192–195, 369–372`).

**Expected:** Explain that contact confirmation/input expired and direct the guest to resume `/simple` or regenerate the current contact step. Do not imply that the guest requested a calculator.

**Minimal fix:** Detect an active simple draft waiting at contact when no live prompt exists, regenerate its prompt or offer an explicit resume action. Add `/simple` to stale-contact callback copy, matching stale simple buttons.

**Maintainability requirement:** Centralize recovery destinations for stale simple and contact actions so two token systems do not produce inconsistent navigation copy.

## Scoped concepts

1. A small explicit navigation context (`initial`, `field_edit`, `service_edit`, `contact_edit`, `expiry_repair`) and return destination, shared by renderer and transition handling.
2. A draft-level owner for accepted contacts; ephemeral prompts authorize actions but should not be their only persistence location.
3. A single recovery policy for stale/expired actions, with `/simple` as the concrete resume destination.

These concepts concern chat navigation only. No widget internals, prices, CRM redesign or generic document-format findings are proposed. Confirmed runtime defects: none in this report; root reproduction is required before promotion into the final findings list.
