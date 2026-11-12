# Chat booking navigation: synthesized concepts brief

Author: Fedor. Date: 2026-11-13. Mode: BRAINSTORM. Target: `../chat_booking_review_brief.md`. Source baseline reported by parent verification: `55ad5db`.

The review supports correcting context-dependent return destinations and preserving accepted contacts before expiring interaction prompts. Initial questionnaire Back works across all three service combinations. No endless navigation loop, autonomous submission, or duplicate delivery was established. A deliberate reverse edge is not a defect merely because the state graph has a cycle.

Scope is the alternative `/simple` chat flow: bath, cottage, combined, contacts, confirmation, saved drafts and calculator handoff only for draft preservation. Widget internals, pricing and CRM architecture are excluded. During reviewer/synthesizer execution, no application source was edited, bot started, real Telegram/CRM connection used, or commit/push performed. This provenance does not constrain a later separately authorized documentation commit.

## Goals vs. non-goals

The goal is to make the existing chat questionnaire predictable during initial entry, editing, interruption and recovery. Preserve accepted answers and keep one clear destination for each visible action. Widget redesign, pricing changes, CRM redesign and live deployment are not goals of this review.

## Alternatives weighed

- Keep one questionnaire predecessor rule for every Back action: retain it for initial entry; the reproduced edit paths show why it is insufficient for editing and recovery.
- Keep accepted contacts only in expiring inquiry prompts: do not retain this as the only recoverable answer store; revoking a prompt must preserve accepted draft answers.
- Replace the whole workflow with a new framework: not justified by the observed defects; reuse existing validators, persistence and submission handling.

These are reviewer recommendations, not choices already approved by the author. The earlier-Send policy described below remains open.

## Reviewer status and evidence provenance

All seven reviewers were actually launched with `fork_turns: "none"`, read their assigned installed persona and supplied reading list, and completed. They received the original brief and code paths, not other reviewers' findings or parent reproductions. Fresh conversation context does not prove exclusion of host instruction files; that exclusion was not tested. No reviewer failed or required a retry.

Persona root: `C:/Users/wasa/.codex/plugins/cache/egm/egm/0.1.1/agents/`.

| Requested reviewer | Installed persona | Status | Original verification | Raw artifact |
|---|---|---|---|---|
| egm-design | design_critic.md | completed | Static reads plus isolated SQLite traces | [design_raw.md](design_raw.md) |
| egm-codebase-details | codebase_details.md | completed | Static reads plus isolated SQLite traces | [codebase_details_raw.md](codebase_details_raw.md) |
| egm-zoom-out | zoom_out.md | completed | Static reads plus isolated SQLite traces | [zoom_out_raw.md](zoom_out_raw.md) |
| egm-comprehension | comprehension.md | completed | Static reads plus isolated SQLite traces | [comprehension_raw.md](comprehension_raw.md) |
| egm-implementation-readiness | implementation_readiness.md | completed | Static only; candidates originally unverified | [implementation_readiness_raw.md](implementation_readiness_raw.md) |
| egm-structural | structural.md | completed | Static only; candidates originally unverified | [structural_raw.md](structural_raw.md) |
| egm-inventive-catalyst | inventive_catalyst.md | completed | Static only; candidates originally unverified | [inventive_catalyst_raw.md](inventive_catalyst_raw.md) |

The implementation-readiness and inventive reviewers returned their complete reports because their persona read-only mandate prevented artifact writes. The synthesizer saved those returned reports with collector notes. All other raw reports were written by their reviewer. Raw reports preserve each lens's original verification status and severity suggestions; synthesis severity below follows reproduced guest impact, not the number of reviewers mentioning an issue.

Each raw report identifies exact reads of `application/simple_booking.py`, relevant `application/inquiries.py`, synchronous/asynchronous `telegram/handlers.py`, `tests/test_simple_booking.py`, `docs/SIMPLE_BOOKING.md`, and the target brief. The parent separately used the existing harness and documented results in [root_reproductions.md](root_reproductions.md). Parent evidence was read only after reviewer dispatch and never supplied to a reviewer. Parent reproduction promotes specific overlapping candidates here without retroactively converting a static-only lens into an executing reviewer.

Runtime reports used `SimpleBookingTests.setUp()/update()/click()/messages()/doCleanups()`, fresh TemporaryDirectory SQLite databases, MemoryCRM and queued outbound payload inspection. They did not run an outbound transport. Fixture clock: 2026-11-12 10:00 Moscow. These are offline handler observations, not live Telegram observations.

## Transition map

| Context | Current route | Assessment / intended destination |
|---|---|---|
| Initial bath | category → bath_day → time → hours → guests → note → contact input → review → explicit Send | Normal required order |
| Initial cottage | category → cottage_day → nights → party → note → contact input → review → explicit Send | Normal required order |
| Initial combined | category → bath_day → time → hours → guests → cottage_day → nights → party → note → contact input → review | Independent bath/cottage dates and counts |
| Initial Back | Previous field in selected service sequence; stored answers retained | Purposeful return; parent checked 6 bath, 5 cottage, 9 combined edges |
| Initial category | Three service choices plus Cancel; no Back | Appropriate first screen |
| Initial contact Back | contact → note | Purposeful questionnaire predecessor before final review |
| Review → visit edit | edit menu → selected field → valid answer → review | Successful path exists |
| Edit-menu exits | Back or Return to review → contact_confirm/full review | Duplicate semantic exits; N6 |
| Field-edit Back | Selected field → questionnaire predecessor, retaining editing flag | Wrong origin; F1 |
| Service edit | edit menu → category → choose service → only missing required fields → review | Missing no-change exit; F2 |
| Contact correction | review → contact_details prompt; draft step remains contact → Back → note | Wrong correction return; contact retention affected; F3 |
| Existing `/simple` draft | Resume/New/Cancel chooser → Resume → saved step | Accepted contacts can be lost; F3 |
| Existing review → `/simple` chooser | Old simple navigation rejected by version; earlier explicit inquiry Send still valid until revoked/expired | Confirmed token-policy difference; P1 |
| Calculator handoff | Active draft → Continue/Open calculator → paused → `/simple` → Resume | Visit retained; accepted contacts can be lost; F3 |
| Invalid field input | Error explanation; current question retained | No repeated-question defect established in baseline |
| Expired date/time | contact/submission validation → invalid field → ordinary questionnaire progression | Correct rejection; replay of valid completed fields on recovery; F4 |
| Stale simple callback | Token/version rejection plus `/simple` recovery instruction | Existing guard to retain |
| Expired contact callback/input | Expiry rejection, or typed contact falls through to calculator guard | Recovery wording mismatch; N1 |
| Cancel/New | Revoke contact prompt; cancel draft or replace with new token/draft | Explicit discard boundary |
| Final Send | Revalidate visit and valid prompt; insert request; mark draft submitted | Explicit confirmation remains required |

The parent reached final review in all three modes and observed zero requests before explicit confirmation. These checks establish the tested paths, not exhaustive proof of every stale-button combination.

## Confirmed prioritized findings

No Blocker was established. Four Major findings below describe contextual navigation and preservation defects. Contact-loss manifestations are deduplicated into one finding with distinct acceptance traces.

Common bath setup **B**: `/simple` → `mode0` (Only bath) → `21.11.2026` → `18:00` → `4` hours → `6` adults → `Нужен чан` → `Анна +79991234567` → final review, without Send.

Common combined setup **C**: `/simple` → `mode2` → same bath values → cottage `20.11.2026` → `3` nights → `8` cottage guests → `Нужен чан` → `Анна +79991234567` → final review.

### F1 — Major: abandoning a field edit opens a different completed question

**Exact trace:** C → `Изменить визит` (`edit`) → hours (`edithours`) → visible `Назад` (`back`). Optionally type `19:00` afterward.

**Actual:** The saved step becomes `time`, with `editing=True`; the start-time prompt shows saved `18:00`. Typing `19:00` changes time and returns to review, while hours remains 4. The guest entered hours editing but is now changing time. This is a contextual destination defect, not an endless loop.

**Expected:** Back abandons the selected edit and returns to the edit menu with unchanged answers.

**Evidence:** `application/simple_booking.py:196–210,272–280`. Runtime confirmed by design D1, codebase CD1, zoom-out Z2, comprehension C1, and parent R2. Readiness IR-2, structural S1 and inventive IC-1 independently identify the same branches statically.

**Minimal correction:** Consult a persisted edit return destination before ordinary predecessor navigation; clear the field-edit marker when abandoning the edit. Keep initial-entry Back unchanged.

### F2 — Major: service editing lacks a visible no-change exit

**Exact trace:** B → `Изменить визит` → service (`editcategory`) → decide to leave without choosing a service.

**Actual:** Keyboard contains exactly `mode0`, `mode1`, `mode2`, `cancel`. Cancel discards the whole draft. Selecting the same service can recover review, but it is an implicit workaround. Parent also exercised a synthetic current-version Back: it returns the first-step notice and stays on category; no such Back is visibly offered.

**Expected:** An explicit return to the edit menu without changing service or discarding the request; initial category should still omit redundant Back.

**Evidence:** `application/simple_booking.py:93–107,196–203,211–217`. Runtime confirmed by design D2, codebase CD2, comprehension C2 and parent R1. Other lenses report overlapping static candidates.

**Minimal correction:** Render and handle a contextual return action only when category was opened from editing.

### F3 — Major: accepted contacts are lost on resume/pause/correction, and correction Back opens wishes

**Exact trace A:** C → `/simple` → `Продолжить` (`resume`).

**Exact trace B:** B → `/start` → `Открыть калькулятор` (`widget`) → `/simple` → `Продолжить`.

**Exact trace C:** B → actual review button `Изменить имя/телефон` (`i:<token>:edit_contact`) → visible Back → re-enter `Нужен чан`. A separate lens used Skip instead; Skip deliberately clears wishes, which is not reported as unintended loss.

**Actual:** A and B show fresh name/phone entry rather than restoring review. In C, Back goes to `note`; draft values lack the previously accepted name and phone; returning from wishes asks for contacts again. The last accepted values exist in expired prompt snapshots rather than the resumable draft. No replacement contact was supplied in C.

**Expected:** Accepted contacts survive all preserving transitions. Back from contact correction restores review with the old accepted contact and no wishes detour. Old confirmation actions may be revoked without removing answers.

**Evidence:** `application/inquiries.py:403–408,1329–1335`; `application/simple_booking.py:131–136,181–194,204–210`. A/B runtime confirmed by zoom-out Z1, comprehension C4 and parent R3/R4; C by design D3, codebase CD3, zoom-out Z3, comprehension C3 and parent R5. Static readiness/structural/inventive findings overlap. All manifestations share path-dependent ownership of accepted contacts; correction also lacks its own return context.

**Minimal correction:** Save validated contacts in the matching simple draft when accepted, or consistently preserve them before every prompt retirement that keeps the draft. Make contact correction's return destination review. Continue to revoke stale submission authorization.

### F4 — Major: repairing expired time replays valid completed fields

**Exact trace:** `/simple` → Only bath → `12.11.2026` → `11:00` → `4` → `6` → wishes → `Анна +79991234567`, reaching review at fixture 10:00 → advance clock two hours → Edit visit → Edit hours → enter `5` → replacement time prompt → enter `13:00`.

**Actual:** Rejecting the expired 11:00 is correct. After accepting 13:00, the next step is `hours`, even though 5 is already saved. Recovery has lost the return destination and follows initial questionnaire progression.

**Expected:** Revalidate required date/time dependencies, retain the saved duration and other valid fields, then return to review without replaying completed questions.

**Evidence:** `application/simple_booking.py:118–129,271–280`; related submission validation `application/inquiries.py:512–525`. **Runtime verified by parent R10 only.** Readiness IR-5 and structural S4 predict broader expired-date/time repair replay statically; their specific bath-date/cottage-date variants remain unverified and are not claimed as independently executed.

**Minimal correction:** Carry a bounded expiry-repair return destination, choosing only remaining invalid/dependent fields before review; do not reset valid saved answers.

## Confirmed minor navigation/copy findings

### N1 — Nit: expired contact feedback does not explain how to recover

**Trace:** B → advance clock 86,401 seconds → press saved Send; then send `Анна +79991234567` as text.

**Actual:** Expired callback says `Подтверждение устарело.` without a recovery instruction. Typed contact shows Continue booking/Open calculator without explaining expiry; the draft remains at contact. Continue can recover, so this is not an endless loop.

**Expected/minimal correction:** State that the contact prompt expired and offer `/simple` or a direct chat-resume action; renew the contact step before generic calculator fallback.

**Evidence:** `application/inquiries.py:333–341,1314–1315`; `telegram/handlers.py:192–195,369–372`; `application/simple_booking.py:230–232`. Codebase CD4, comprehension C5 and parent R9 execute overlapping cases; callback-copy behavior is also read statically by other lenses.

### N2 — Nit: final review Back duplicates the wishes-edit path with an unclear destination

**Trace:** Complete cottage-only request through final review → visible Back.

**Actual:** Back opens wishes despite Edit visit already offering wishes. No infinite loop is observed.

**Expected/minimal correction:** Use a clearly labeled meaningful destination at final review, or remove the redundant Back there; retain initial contact-entry Back and contextual correction exits.

**Evidence:** Parent R6; `application/inquiries.py:477–482`; `application/simple_booking.py:201–210`.

### N3 — Nit: untouched draft adds an unnecessary continuation choice

**Trace:** `/simple` → choose no service → `/simple` again.

**Actual:** Answers are `{}`, yet Continue/New/Cancel is shown.

**Expected/minimal correction:** Render the first service screen directly for an untouched empty draft, retaining the chooser when entered answers need preservation.

**Evidence:** Parent R7; `application/simple_booking.py:63–70`.

### N4 — Nit: unsolicited review text receives a contact-input error

**Trace:** B → send `Thanks` while review buttons are displayed.

**Actual:** Reply requests a valid name and phone. The draft remains at contact and does not submit automatically.

**Expected/minimal correction:** Refer the guest to review actions; accept replacement contact text only under a defined contact-correction context.

**Evidence:** Parent R8; `application/inquiries.py:371–395`; shared `contact` draft step in `application/simple_booking.py:230–232`.

### N5 — Nit: edit buttons repeat input instructions

**Trace:** C → Edit visit → inspect emitted date-field buttons.

**Actual:** Bath-date and cottage-date labels contain 70 and 72 characters, including date format and example date. This is verified queued keyboard content; no live-device clipping was tested.

**Expected/minimal correction:** Use short field names such as `Дата бани` and `Дата заезда`; keep format and example in the question displayed after selection.

**Evidence:** Parent R12 verifies inventive static label observation; `application/simple_booking.py:103`, `LABELS` at lines 9–17.

### N6 — Nit: edit menu has two exits to the same review

**Trace A:** B → Edit visit → Back. **Trace B:** Separate B → Edit visit → Return to review.

**Actual:** Both reach step `contact`, fresh `contact_confirm` and the full review. They provide duplicate semantic destinations with different labels.

**Expected/minimal correction:** Keep one explicit `Вернуться к проверке` action on the edit menu.

**Evidence:** Parent R13; `application/simple_booking.py:102–106,199–210`.

## Confirmed behavior requiring a product-policy decision

### P1 — Earlier explicit Send remains valid while continuation choice is pending

**Exact trace:** C → retain actual Send callback from review → `/simple` → leave Continue/New/Cancel unanswered → click retained Send.

**Actual:** Exactly one request is created; the simple draft becomes submitted. The guest explicitly clicked Send on the unchanged earlier review. This is neither autonomous nor duplicate submission and does not establish lack of user consent. Older simple navigation buttons are invalidated by the new draft version, while the independent confirmation token remains usable.

**Policy choice:** Prefer a consistent current-screen rule: presenting the continuation chooser preserves answers and retires earlier confirmation; Continue rebuilds review with a fresh Send. Alternatively, deliberately retain the earlier unchanged Send as an accepted capability. Do not silently treat this product choice as a proven Major authorization defect.

**Evidence:** Parent R11 confirms the behavior predicted statically by inventive IC-5; `application/simple_booking.py:63–70`; `application/inquiries.py:1305–1328,494–525,559–560`. If changed, explicitly preserve contacts before retiring the old prompt to avoid F3.

## Proposed concept, reuse and trade-offs

Retain the existing service-dependent `steps()`, field validation, missing-service-field collection, draft persistence and submission machinery. A new workflow framework, widget change or CRM redesign is not warranted by these findings.

Resolve the central contradictions with a small explicit distinction between the field displayed and why it is active. Initial entry, field editing, service completion, contact correction and expiry repair need different return destinations while sharing validators. This is the inventive lens's segmentation proposal, compatible with the zoom-out lens's minimal-reuse constraint. A bounded return context is preferable to an unrestricted navigation stack unless later requirements establish the need.

Separate accepted draft answers from temporary authorization prompts. Contacts belong to durable request answers; inquiry tokens represent revocable interaction capabilities. Expiring a prompt must not erase an answer. This resolves the inventive lens's extraction contradiction while retaining existing token checks. Define one authoritative contact representation so copying snapshots does not introduce two competing sources of truth.

Compatibility matters because `editing` and `complete_missing` are already persisted. Missing new context should retain reasonable legacy entry semantics; resuming or leaving an edit should normalize obsolete flags. A schema migration has not been established as necessary. Keep old confirmation revocation and explicit Send behavior intact.

## Acceptance coverage for a future implementation

1. Retain the parent's 20 working initial-entry Back edges across bath/cottage/combined; preserve independent dates and guest counts; create no request before explicit confirmation.
2. Every editable field, including category, offers an unchanged-answer return to its actual origin. Repeat after reopening the repository and while completing newly required service fields.
3. Re-run F3 traces before/after a previous visit edit, after invalid replacement contact input, after repository reopen and through calculator pause/resume. Preserve accepted contacts while rejecting old confirmation callbacks.
4. Re-run F4; additionally reproduce bath-date, cottage-date and combined expiry variants before claiming them fixed. Ask only for invalid/dependent values, preserve all other answers, then return to review.
5. Verify N1–N6 output and destination against their actual contexts. Keep rejection notices specific and actionable.
6. Cover cancellation, restart, foreign/stale callbacks and repeated confirmation with existing safety checks. Review current-suite coverage before adding focused regression scenarios; do not duplicate implementation assertions.
7. Verify short field labels and the single edit-menu exit. Record and test the chosen P1 earlier-confirmation policy; no outcome may create duplicate requests.

## Optional backlog and unverified candidates

These are not counted as confirmed navigation defects or promoted to Major runtime failures:

- Static query-growth observation (design): unchanged review rendering can create further quote revisions/prompts. No sustained-use growth measurement or bottleneck was established. Consider only if operational data warrants it.
- Static observability proposals (codebase): privacy-safe transition reason/action events may ease debugging. Lack of telemetry is not a proven guest-facing defect. Avoid raw names, phones, wishes and bearer tokens in logs.
- Broader expiry-repair variants described by readiness/structural need reproduction beyond parent R10.
- Inventive stale-Send behavior and edit-label content were subsequently parent-verified as P1 and N5 above; the lens itself performed static inspection only.

No reviewer or parent result justifies calling an ordinary Back edge a loop, alleging autonomous confirmation, or claiming duplicate CRM delivery.

## Key decisions and next steps

The agreed scope is chat booking only, with no bot startup. The review recommends correcting contact preservation and contextual returns before polishing labels and duplicate exits. The guest-facing confirmation policy in P1 should be settled before implementing it. No application correction has been made or represented as verified; a future change should add focused regression coverage for the reproduced traces and retain the working initial-entry paths.
