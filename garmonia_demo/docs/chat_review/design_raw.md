# Independent design critique: alternative chat booking

Role: Skeptical Architect-Brainstormer. Mode: BRAINSTORM. Date: 2026-11-13.

## Evidence and boundaries

Read the exact persona `C:/Users/wasa/.codex/plugins/cache/egm/egm/0.1.1/agents/design_critic.md` first. The delegated instruction to produce this report authorizes this report file despite the persona's default read-only wording. No production code was edited, bot started, Telegram contacted, CRM accessed, or git mutation performed.

Files read under `I:/Пет проект/ULTIMATIVE3000/garmonia_demo`: `docs/chat_booking_review_brief.md` (1–33), `application/simple_booking.py` (1–283), `application/inquiries.py` (navigation/contact/submission sections 275–410, 454–564, 1300–1348, plus targeted symbol search), `telegram/handlers.py` (1–110, 160–190, plus targeted simple routing search), `tests/test_simple_booking.py` (1–292), `docs/SIMPLE_BOOKING.md` (1–42). Additionally searched `storage/repository.py` for draft table initialization. The initial large combined read was truncated; focused UTF-8 reads supplied the relevant implementation and tests.

Verification: isolated offline runs imported `SimpleBookingTests`, called `setUp()` to create a fresh TemporaryDirectory SQLite database for each scenario, used its real QuoteHandlers and MemoryCRM, inspected queued outbound payloads, and called `doCleanups()`. No Worker or outbound transport was invoked. Command ran Python with `-B` from `I:/Пет проект/ULTIMATIVE3000`. An initial attempt from the package directory failed import before executing any scenario; retry from the parent completed all three reproductions with exit code 0. These are concrete runtime findings, not static suspicions. Full existing suite was not rerun by this reviewer.

## Transition map

- Bath: category -> bath_day -> time -> hours -> guests -> note -> contact input -> full review -> explicit submit.
- Cottage: category -> cottage_day -> nights -> party -> note -> contact input -> full review -> explicit submit.
- Combined: bath sequence -> independent cottage sequence -> note -> contact input -> full review -> explicit submit.
- Initial Back: previous item in the selected service's questionnaire; values remain in draft. These deliberate reverse edges are not loops.
- Review -> edit menu -> field: valid replacement returns to review. Actual Back ignores edit origin and moves to the previous questionnaire field.
- Review -> edit menu -> category: choices or cancel entire draft; no return action. Selecting a mode collects missing fields and then returns to review.
- Review -> contact correction: shared prompt becomes contact_details while simple draft step remains contact. Actual Back goes to note.
- /simple with saved draft: offers resume, new, cancel. Resume rerenders saved step. Calculator handoff pauses the draft; /simple can reactivate it. Stale simple callbacks are bound to token/version; stale contact confirmations have their own expiring token.

## Confirmed findings

### D1 — Major: Back exits a field edit into an unrelated questionnaire field

Scope: `application/simple_booking.py:196–198,201–210,271–280`; origin context is encoded only as `values.editing` and Back does not consult it.

Exact trace: `/simple` -> bath only -> `21.11.2026` -> `18:00` -> `4` -> `6` -> wishes `Нужен чан` -> `Анна +79991234567` -> full review -> `Изменить визит` (`edit`) -> hours (`edithours`) -> `Назад` (`back`).

Actual: persisted step is `time`; outbound screen is the bath start-time prompt with saved `18:00`, rather than the field edit menu. Contacts remain saved. Expected: abandon the hours edit and return to the edit menu (or clearly labeled review return) without traversing completed unrelated questions. This is an incorrect contextual destination, not an infinite loop.

Minimal correction: persist an edit return target; consume Back from a field edit by restoring that target and clear the editing flag. Preserve initial-entry Back semantics. Verification: reproduced in isolated temporary SQLite; correction not implemented or tested.

### D2 — Major: Service editing cannot be abandoned without choosing a service or cancelling the whole request

Scope: `application/simple_booking.py:93–94,105–107,196–198,201–203`.

Exact trace: complete a combined request with bath `21.11.2026 18:00`, 4 hours, 6 adults; cottage `20.11.2026`, 3 nights, 8 guests; wishes and contact as above -> full review -> `Изменить визит` -> service (`editcategory`).

Actual: queued keyboard actions are exactly `mode0`, `mode1`, `mode2`, `cancel`. There is no Back or return-to-review button. Expected: leave this edit without changing service or cancelling the request. Selecting the same service can recover the review, but that hidden workaround does not meet the stated every-edit-screen exit requirement.

Minimal correction: show a contextual return action when category is entered from edit; keep the initial category screen free of a redundant Back button. Verification: reproduced by inspecting the actual queued keyboard from isolated temporary SQLite; correction not implemented or tested.

### D3 — Major: Abandoning the first contact correction loses previously entered contacts

Scope: `application/inquiries.py:403–408,1329–1335`; `application/simple_booking.py:131–136,204–210`. Contact data exists only in the prompt snapshot immediately after first entry. Contact correction changes the prompt kind to contact_details, while Back copies contacts only from contact_confirm and then expires the prompt.

Exact trace: complete a bath request and enter `Анна +79991234567` -> full review -> `Изменить имя/телефон` (actual second keyboard row callback) -> `Назад` -> wishes screen -> `Пропустить`.

Actual: after contact correction, draft values contain neither client_name nor client_phone; Back goes to note and expires the contact_details prompt; advancing from note displays initial name/phone entry again instead of review with the earlier contact. Expected: leaving correction retains the previously accepted name and phone and provides a return to review. Skip explicitly clears wishes, so that effect is not reported as data loss; the finding concerns only the unrelated contacts.

Minimal correction: persist accepted contact data in the canonical simple draft when it is parsed, or copy it from both contact_details and contact_confirm snapshots before expiring either prompt. Give contact correction its own return target. Verification: reproduced in isolated temporary SQLite; correction not implemented or tested.

## Concept improvements and architecture requirements

1. **Major; state architecture / resource amplification.** Separate the durable answer model from navigation context: explicit phase (`collect`, `edit_field`, `edit_service`, `edit_contact`, `review`), active field, and return target. The three confirmed traces demonstrate why one `step` plus transient flags cannot reliably describe both entry and correction. Require persistence/restart tests for each phase and require every edit to have an unchanged-answer exit.
2. **Major; durable ownership of contact answers.** Treat accepted name/phone as draft answers, and confirmation prompts as revocable views of a particular draft version. Prompt expiry should revoke authorization to submit, not erase the only recoverable copy of an answer. D3 establishes the current risk; enforce the invariant across contact correction, Back, pause, and resume.
3. **Nit; Cost, Quota & Token Economics.** Unchanged review returns currently pass through contact(), which saves another quote revision and inserts another prompt (`simple_booking.py:138–155`). This is a static observation; growth under sustained use was not measured or reproduced, and no operational bottleneck is claimed. At concept level, require review rendering to have bounded side effects and revoke/supersede prompts explicitly. Avoid inventing QPS or token-budget targets: this chat flow has no demonstrated LLM call. Set concrete load/retention targets only from actual expected usage.

No additional suspected issue is promoted to a confirmed defect. Widget internals, price calculation, and CRM architecture remain excluded.
