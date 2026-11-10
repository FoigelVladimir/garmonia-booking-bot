# Garmonia Telegram demo

- **Author** Fedor
- **Status** Proposed
- **Date** 2026-11-11

## Overview

An organizer uses a Telegram widget to put together a three-hour bath visit for two to eight adults. They can add a hot tub and a treatment, see the price breakdown and an approximate share per guest, and save a text summary to discuss with friends. When the group is ready, the organizer enters a preferred date and time in the bot chat and explicitly sends the saved selection to a test administrator.

The administrator receives the selected package and preferred time together. They can review the request, ask a question, suggest a time, or decline. During a pilot, the administrator checks availability manually in the booking system the venue uses and replies in Telegram.

## The Problem

An organizer needs to compare options and agree on a budget with friends before committing to a date. If they have to restate the group size and extras when they ask about availability, the earlier work is lost. The demo tests whether one saved quote can support both group discussion and a later request to an administrator. The size of that improvement over the venue’s current booking path remains a product question.

## Goals

- Show the total, itemized charges and approximate share per guest for the supported package. Display the demo pricing notice and route a cottage or an unsupported price case to manual clarification.
- Let the organizer save, reopen and share a quote without notifying an administrator. The shareable text contains the chosen package and estimate.
- Send the saved selection, date and preferred time after explicit confirmation. Show whether the request was saved, delivered or taken up by the test administrator. The customer continues in Telegram with the same selection.
- Let the customer complete the same path through ordinary bot messages and buttons when the widget is unavailable.

## Non-Goals

- Live calendar, automatic reservations, slot holds and payments.
- Direct YCLIENTS integration and transfer of the package to an external form. A separate reference link is optional and outside the main customer journey.
- Automated cottage pricing, child rates, discounts and unequal splits.
- Changes to the earlier MVP or proof of commercial impact from the demo alone.

The [working specification](<Спецификация демо.md>) defines product behavior. This design and its [implementation contract](implementation_contract.md) define how to build it and supersede older technical proposals in the foundation and catalog draft. The [concept brief](concepts_brief.md) preserves the product rationale. All components below are planned.

## Open Questions

The screen layouts and customer-facing wording are reviewed on wireframes before widget layout begins. Before a real pilot, confirm the units for guest and treatment charges, the resource combinations, and the venue’s process for checking availability. The demo uses the documented assumptions and a test administrator.

## Critical User Journeys

| Journey | Given | When | Then |
| --- | --- | --- | --- |
| Compare and share | The organizer opens the bot without a date. | They select a three-hour visit for six adults with the Harmony tub on a weekend, save it and ask for a shareable summary. | The quote shows 21,500 RUB and approximately 3,584 RUB per guest. The organizer receives an ordinary text message to forward. No inquiry is created. |
| Submit a preferred time | The organizer has a saved quote. | They enter a date and time and confirm sending to the test administrator. | The administrator receives the saved selection and preferred time. If the tariff changed, the bot asks the organizer to accept the revised quote before sending. The customer sees the request status. |
| Use the ordinary button flow | The widget is unavailable on the customer’s device. | The customer chooses the same package through bot messages and buttons. | The price and saved selection match the widget path. The customer can still share the quote and submit an inquiry. |
| Ask for manual clarification | The organizer selects the cottage or requests conditions outside the calculation. | They review the known items and confirm sending the request. | The card preserves the requested details and identifies what needs clarification. The full total and share remain unset. |

## Technical Plan

The working specification sets the baseline for the demo. A separate Python application in `garmonia_demo/` runs one bot process, uses SQLite for storage, and runs one worker for outgoing Telegram messages.

```text
Widget and chat buttons --> Telegram adapter --> Application operations
Test administrator     --> Telegram adapter         |--> Pricing and catalog
                                                     +--> SQLite (outbox)
                                                             |
                                                     Delivery worker --> Telegram
```

| Component | Responsibility |
| --- | --- |
| Catalog and pricing | Load versioned rules and validate selections. Return itemized amounts in kopecks and an approximate share in whole rubles. An unsupported but valid request keeps its known items and carries no full total. |
| Quote and request operations | Check ownership and revisions, save immutable quote snapshots, collect the requested date and time, and require explicit confirmation before queuing delivery. |
| SQLite | Store catalog versions, quotes, revisions, message sessions, requests, administrator actions and delivery jobs. Save a confirmed request, its event and its delivery job in one transaction. |
| Telegram adapter and widget | Map widget queries and chat buttons to the same server operations. The widget previews prices locally using rules derived from the catalog. The server recalculates before saving or submitting. Dates and shareable text travel as ordinary chat messages. |
| Delivery worker | Send the saved request to the test chat and record the outcome. Retry definite temporary failures within the configured limit. For an uncertain result, expose the status and require an explicit resend. |

The [implementation contract](implementation_contract.md) specifies the runtime, SQLite constraints, widget wire format, date mapping, authorization and recovery. Both interfaces use the same application operations. The bot resolves the quote from the authenticated message context. It answers the widget after local processing and publishes edits separately. The menu recovers a saved quote if the message edit fails.

A **quote** is the organizer's editable selection; a **quote revision** is an immutable price snapshot. An **inquiry** is the confirmed request linked to an accepted revision, and a **delivery job** records a Telegram send. Quote state, price freshness, inquiry progress and delivery are independent. The customer sees a saved inquiry, a card accepted by Telegram, and an explicit administrator claim as separate events.

The new application lives in `garmonia_demo/`. The existing MVP remains outside this application. Internal module boundaries can change while the public commands and acceptance checks stay available.

## Alternatives Considered

| Option | Benefit | Reason to defer or exclude |
| --- | --- | --- |
| Integrate with YCLIENTS in the demo | A supported integration could carry over the selection or show available times. | The demo ends with a complete request in Telegram. Live availability requires access and confirmed rules for combining the bath, hot tub and practitioner. The administrator can check availability manually during a pilot. |
| Calculate the bath and cottage in full | Both products would have a complete estimate. | Cottage stays use different rental periods, inclusions and pricing rules. The demo shows a cottage card and collects the request for manual clarification. |
| Confirm a booking after selecting a preferred time | The organizer could complete the journey in one interaction. | A requested time carries no availability information. The demo shows the status of the request and supports an administrator reply. |
| Use public prices as binding quotes | The organizer would see a firm amount before contacting the venue. | Some units and conditions remain unconfirmed. The demo uses versioned estimates with explicit assumptions. The venue confirms the live rules before a pilot. |
| Send the admin card synchronously during confirmation | Fewer components. | A network failure would obscure whether the inquiry was saved or sent. A persisted outbox enables restart recovery and explicit handling of uncertain sends. |
| Ship only chat buttons or only a widget | One interaction to build and test. | Chat-only cannot demonstrate the widget benefit; widget-only loses the fallback. Both use the same operations and calculator. |
| Wait for sales data before building the demo | Existing data could help estimate commercial impact. | The demo can already test whether organizers understand the options, can share a quote and can submit it without re-entering the selection. Sales impact is a separate pilot question. |

These options follow the [concept brief](concepts_brief.md#рассмотренные-альтернативы). The scope of YCLIENTS follows the [working specification](<Спецификация демо.md#что-показываем>).

## Detailed Implementation

The phase gates are sequential. Commands run from the repository root on Windows after creating `.venv` (on Linux use its `bin/python`). All commands and paths below are planned. Automated tests use a temporary database and fake Telegram transport. Only the two live commands use the dedicated test bot.

| Phase | Deliverable and command | Exit check |
| --- | --- | --- |
| 0. Bootstrap and preflight | `py -3.12 -m venv .venv`; `.venv/Scripts/python -m pip install -r garmonia_demo/requirements.txt`; `.venv/Scripts/python -m garmonia_demo.smoke`. Create `app.py`, config, `telegram/transport.py`, `tests/fake_telegram.py` and a test-only private chat harness. Expose `Transport.call(method, payload, timeout)` for the real and fake clients. | Ordinary-button entry and a catalog-backed proof widget work in Telegram. Send, query, answer and edit succeed, and the size report and observed deadline pass. Use the old MVP build and transport checks for reference. Keep smoke state separate from the demo DB. |
| 1. Pricing and local parity | `.venv/Scripts/python -m unittest garmonia_demo.tests.test_pricing garmonia_demo.tests.test_widget`; `.venv/Scripts/python -m garmonia_demo.build_widget`. Add `config/catalog.json`, `domain/pricing.py`, `widget/emulator.html`, and build output `var/widget.html` plus `var/widget-sizes.json` under the app. The emulator loads the same generated widget and stubs the Telegram bridge, exposing the actual widget calculation and synthetic state updates. Have the Python tests invoke `node garmonia_demo/tests/widget_parity.mjs` (Node.js 24.x, dev only), executing the exact embedded calculator against server-generated fixtures. | Enumerate 420 widget/server comparisons, check fixture and manual results, and report raw, compressed and maximum request, answer and both state field sizes. |
| 2. Storage and quote recovery | `.venv/Scripts/python -m unittest garmonia_demo.tests.test_quotes garmonia_demo.tests.test_polling`. Add `storage/migrations/001_initial.sql`, `storage/repository.py` and `application/quotes.py`; wire ordinary bot handlers, a durable poll checkpoint and the shared outbound worker for state edits and chat messages. | After restart reopen a saved quote; reject wrong owner and stale cross-message edits; replay a committed update or operation safely. Test expiry and retain the share text before any inquiry. |
| 3. Interaction and widget | `.venv/Scripts/python -m unittest garmonia_demo.tests.test_widget garmonia_demo.tests.test_chat`; open `garmonia_demo/widget/emulator.html` via a local server started with `.venv/Scripts/python -m http.server 8000` from the repository root. Review and obtain project owner approval on `widget/ux_flow.md` before widget layout; then add `widget/skeleton.html`, `telegram/widget_adapter.py` and `telegram/views.py`. In this phase actions 2 and 3 show “not available yet” without mutation until consent handling ships in phase 4. | Both interfaces save the same selection; the emulator exercises stale replies and catalog replacement; wireframes and widget cover all required screens, states and themes. |
| 4. Inquiry and delivery | `.venv/Scripts/python -m unittest garmonia_demo.tests.test_inquiries garmonia_demo.tests.test_delivery`. Add `application/inquiries.py` and `delivery/worker.py`; enable date collection, repricing acceptance and final consent. Extend the fake transport with definite failures, accepted send plus lost reply, and delayed results. | Verify tariff boundaries, explicit consent, one active inquiry, replacement and intentional retry, both lease crash points, replay and stale admin actions. Recover an uncertain send without a card and prove late responses do not reactivate the request. |
| 5. Full test demo | `.venv/Scripts/python -m unittest discover -s garmonia_demo/tests`; rebuild the widget and run `.venv/Scripts/python -m garmonia_demo.app`. Document settings, test chat, reset and walkthrough in `garmonia_demo/README.md`; keep generated artifacts, DB and local settings untracked. | Run both Telegram paths and validate sizes on the final build. Share, restart, reopen, reprice, submit, claim and send a test proposal. Check equal totals across widget, saved quote and admin card and the three distinct customer status messages. No availability or booking confirmation. |
