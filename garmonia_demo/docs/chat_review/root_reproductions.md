# Parent verification: chat booking transitions

Date: 2026-11-13. Source baseline: `55ad5db`. This is independent parent verification, not a replacement for the seven Goldfish reports.

## Method

Each scenario imported `SimpleBookingTests` from `garmonia_demo.tests.test_simple_booking`, ran `setUp()`, exercised its real handler through `update()` and `click()`, and ran `doCleanups()`. Every case used temporary SQLite and MemoryCRM. Outbound payloads were inspected in the queue; no real transport, bot process, or CRM connection was invoked. The fixture clock was 2026-11-12 10:00 Moscow. Contact examples were fixture data, not customer data.

Application source files were not edited. Findings below describe observed outputs, not proposed fixes already applied.

## Initial-entry coverage

For each service mode, walk every input step; press Back, check the predecessor, re-enter its saved answer, check the original input step, and continue. Also exercise Back from initial contact entry to wishes and advance again. Finish by entering valid contacts and verify no inquiry exists before explicit confirmation.

| Service | Back edges checked | Reached final review | Inquiry created before confirmation |
|---|---:|---|---|
| Bath only | 6 | Yes | No |
| Cottage only | 5 | Yes | No |
| Combined | 9 | Yes | No |

These 20 deliberate reverse edges worked. They are not defects merely because the abstract graph contains cycles.

## Verified scenarios

### R1: Returning from service editing

Complete bath request -> final review -> `edit` -> `editcategory`. The visible actions are exactly three service choices and Cancel. No unchanged-answer return is offered. A synthetic Back using the current token/version returns the first-step notice and does not leave category. The synthetic call tests the handler; there is no visible Back to click on that screen.

Expected: retain no Back on initial service entry, but offer return to the edit menu when service is being corrected.

### R2: Returning from a field edit

Complete combined request -> final review -> `edit` -> `edithours` -> visible Back. Observed step: `time`, with `editing=True`, rather than the edit menu. This is a contextual destination defect, not an endless loop.

### R3: Resume after accepted contact entry

Complete combined request including name and phone and reach review -> `/simple` -> Continue. Observed active prompt kind: `contact_details`; last message asks for name and phone again. The accepted contact values were not restored into the simple draft.

### R4: Pause and resume after accepted contact entry

Complete bath request and reach review -> `/start` -> Open calculator -> `/simple` -> Continue. Observed active prompt kind: `contact_details`; last message asks for contacts again. Calculator rendering is outside this audit; only chat draft preservation was checked.

### R5: Back from contact correction

Complete bath request -> Edit name/phone using the real confirmation button -> visible Back. Observed step: `note`; the persisted simple draft has neither accepted contact field. Both the destination and the missing restoration belong to the contact-phase problem.

### R6: Redundant Back on final review

Complete cottage request -> visible Back. Observed destination: wishes (`note`), despite the separate Edit visit action already providing access to wishes. There is no infinite loop; this is a competing navigation path with an unclear destination.

### R7: Empty-draft continuation menu

`/simple` -> no service selected -> `/simple` again. Observed answers: `{}`; screen offers Continue/New/Cancel. No entered answer needs preservation. This extra decision is a minor UX issue, not loss of data.

### R8: Text on the review screen

Complete bath request -> send `Thanks` as text. Draft remains at `contact`; the response asks for a valid name and phone, although the current screen asked for confirmation through buttons. Existing confirmation is not submitted automatically. A message directing the guest to the review actions would match the current screen better.

### R9: Expired contact prompt

Complete bath request -> advance the fixture clock by 86,401 seconds -> send a contact-shaped message. Observed response offers Continue booking/Open calculator without explaining expiration. The draft still points to `contact`. This is recoverable through Continue, not an endless loop.

### R10: Repairing expired time during an edit

Create a bath request for 12.11.2026 at 11:00, reach review at the fixture's 10:00 -> advance time by two hours -> Edit visit -> Edit hours -> enter 5. The handler correctly requests replacement time. Enter 13:00. Observed next step: `hours`, even though 5 is already saved. Completed questions are replayed because recovery no longer knows the edit's return target.

### R11: Old Send after opening the continuation decision

Complete a combined request -> retain its real Send callback -> `/simple` -> leave the Continue/New/Cancel choice unanswered -> click the retained Send button. Observed inquiry count becomes 1 and the simple draft becomes submitted. This is an explicit click on the unchanged earlier review, not an autonomous or duplicate submission. The behavior is confirmed; whether that earlier capability should be retired by the new decision screen is a UX consistency decision. The two token systems currently treat old navigation and old confirmation differently. Prefer preserving answers and renewing confirmation when the guest chooses Continue, but do not describe the current trace as bypassing user consent.

### R12: Verbose edit-menu labels

Complete combined request -> Edit visit -> inspect emitted keyboard. The bath date and cottage date button labels are 70 and 72 characters respectively and include the date format plus the example date. They are copied from instructional questions. This is verified payload content, not a claim about clipping on a live device. Prefer short field names such as Date of bath and Cottage arrival date; keep input instructions on the field's question screen.

### R13: Duplicate exits on the edit menu

The edit menu shows both Back and Return to review. Separate temporary-database traces through each action reach step `contact` with a fresh `contact_confirm` prompt and the full review. They are two visible exits with the same semantic destination. Keep one explicit Return to review action.

## Interpretation

The evidence supports two shared causes: edit/recovery paths lack an explicit return destination, and the saved step `contact` does not distinguish contact input, correction, and review while accepted contacts can remain only in an expiring prompt. Fix these before polishing minor wording and empty-draft menus. No finding here proves an endless loop, an automatic submission, or duplicate CRM delivery.
