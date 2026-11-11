# Goldfish Annotated Review Report

Status: resolved

**Target:** [garmonia-demo.md](garmonia-demo.md) (full file), with [implementation contract](implementation_contract.md).
**Input:** [Consolidated review](consolidated_review_report.md). Ten fixes applied to the design, zero contested, escalated, declined or unaddressed. Runtime checks remain phase gates.

## Prioritized Findings & AI Suggestions

### A1 — Blocker

- **Review references:** Z2, Z3, D5, I2, I5, R1 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Specify the Python and library versions, widget transport and polling offset behavior. Start with a test bot check for send, query, answer and state edit, including ordinary-button entry. Prove that a representative catalog-backed widget fits and that the reply fits the Telegram deadline. Use the earlier MVP's transport and build checks as references.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [Transport and first test](implementation_contract.md#transport-and-first-test). Runtime, raw HTTPS calls, checkpoint/replay and test-bot preflight.

### A2 — Blocker

- **Review references:** D3, D4, I1, R2 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Write the SQLite constraints and transaction rules for replay, saved quote revisions, and inquiry attempts. Verify the sender and message first. Replay the same completed operation before the revision check, reject changed input with the same key, and use the quote revision to guard edits across sessions. Test a fresh nonce after reply loss, one active inquiry, explicit replacement and intentional retry after a terminal outcome.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [Storage and concurrency](implementation_contract.md#storage-and-concurrency). Keys, version checks, one active inquiry, replacement and intentional retry.

### A3 — Blocker

- **Review references:** Z6, D2, D4, I3, R3 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Define recovery after a possible Telegram send. Persist when a network call may begin, route abandoned in-flight jobs to uncertain, and retry definite failures on a bounded schedule. Give allowlisted administrators a way to find a request without the original card. Preserve the inquiry number and guard late acknowledgments against cancelled or replaced requests.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [Delivery and recovery](implementation_contract.md#delivery-and-recovery). Lease and send phases, bounded retries and recovery by ID without a card.

### A4 — Major

- **Review references:** Z1, I2, R8 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Align the widget preview and server result. Compare all 420 supported priced selections, including the contract fixtures, and cover manual estimates without a total. Evaluate compact price data generated from the canonical calculator against the widget budget.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [Pricing, dates and consent](implementation_contract.md#pricing-dates-and-consent). Compact pricing terms, exhaustive parity and manual fixtures.

### A5 — Major

- **Review references:** D5, I2, R4, R8 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Define the widget response and state shapes for success, errors, stale replies, manual estimates and catalog changes. Select one refresh path. Test an old widget against a new catalog and a reply that arrives after a newer state update. Enforce the size limit separately for each data field.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [Widget protocol](implementation_contract.md#widget-protocol). Wire envelopes, new-widget refresh and independent byte limits.

### A6 — Major

- **Review references:** C1, D1, I1, I4, R5 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Bring the date and consent rules into the walkthrough. Choose the tariff profile explicitly before a date is known. Define the supported date and time mapping and the source of special conditions. Accept a changed quote as a new revision before separately confirming delivery of that revision.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [Pricing, dates and consent](implementation_contract.md#pricing-dates-and-consent). Default profile, Moscow date rules, separate repricing and send consent.

### A7 — Major

- **Review references:** Z5, C2–C4, D7, I4, R7 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Define what the organizer and administrator see. Separate request saved, accepted by Telegram, and taken up by an administrator. Approve wireframes before layout, including the three screen roles, fallback and error states. Run both paths on the test bot and show sharing, repricing, a test administrator proposal, and recovery after restart without re-entry.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [UX, access and retention](implementation_contract.md#ux-access-and-retention). Wireframe gate, end-to-end walkthrough and distinct customer statuses.

### A8 — Major

- **Review references:** Z2, R1, R6, R9 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Make the phases runnable in order. Add runtime and test setup before the first automated tests, and bot wiring before the chat flow. Give each phase a command and a measurable result. Assign the new emulator, fake transport and size report to specific interfaces.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [Detailed Implementation](garmonia-demo.md#detailed-implementation). Sequential commands, fake transport, emulator and size report.

### A9 — Major

- **Review references:** C2, D6, D7, I4, R9 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Define the test-chat allowlist, administrator reply binding, automatic 14-day retention and single-process capacity. Record the trade-offs of persisted versus synchronous delivery and using both interfaces versus a single interface. Keep the comparison to the current venue flow as a pilot question.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [UX, access and retention](implementation_contract.md#ux-access-and-retention). Chat and actor checks, bound replies and automatic expiry. The design adds delivery and interface alternatives.

### A10 — Minor

- **Review references:** Z4, D8, I5, R8 (see stage reports in the consolidated review).
- **Discrepancy and acceptance check:** Clarify the planned status, role and entity names, document precedence and diagram edges. Show price freshness as its own state. Keep exact wire examples in the contract and mark flexible file boundaries.
- **AI suggestion:** PROPOSE FIX — applied.
- **Edit:** [Technical Plan](garmonia-demo.md#technical-plan). Terms, precedence, diagram edges and independent price freshness.
