# Garmonia demo review

The demo can proceed to design remediation. Before coding, specify the Telegram transport, inquiry rules and recovery after an uncertain send. The core customer path, separate test chat and manual availability check remain the design baseline.

| ID | Priority | Action and acceptance check | Findings |
| --- | --- | --- | --- |
| A1 | Blocker | Specify the Python and library versions, widget transport and polling offset behavior. Start with a test bot check for send, query, answer and state edit, including ordinary-button entry. Prove that a representative catalog-backed widget fits and that the reply fits the Telegram deadline. Use the earlier MVP's transport and build checks as references. | Z2, Z3, D5, I2, I5, R1 |
| A2 | Blocker | Write the SQLite constraints and transaction rules for replay, saved quote revisions, and inquiry attempts. Verify the sender and message first. Replay the same completed operation before the revision check, reject changed input with the same key, and use the quote revision to guard edits across sessions. Test a fresh nonce after reply loss, one active inquiry, explicit replacement and intentional retry after a terminal outcome. | D3, D4, I1, R2 |
| A3 | Blocker | Define recovery after a possible Telegram send. Persist when a network call may begin, route abandoned in-flight jobs to uncertain, and retry definite failures on a bounded schedule. Give allowlisted administrators a way to find a request without the original card. Preserve the inquiry number and guard late acknowledgments against cancelled or replaced requests. | Z6, D2, D4, I3, R3 |
| A4 | Major | Align the widget preview and server result. Compare all 420 supported priced selections, including the contract fixtures, and cover manual estimates without a total. Evaluate compact price data generated from the canonical calculator against the widget budget. | Z1, I2, R8 |
| A5 | Major | Define the widget response and state shapes for success, errors, stale replies, manual estimates and catalog changes. Select one refresh path. Test an old widget against a new catalog and a reply that arrives after a newer state update. Enforce the size limit separately for each data field. | D5, I2, R4, R8 |
| A6 | Major | Bring the date and consent rules into the walkthrough. Choose the tariff profile explicitly before a date is known. Define the supported date and time mapping and the source of special conditions. Accept a changed quote as a new revision before separately confirming delivery of that revision. | C1, D1, I1, I4, R5 |
| A7 | Major | Define what the organizer and administrator see. Separate request saved, accepted by Telegram, and taken up by an administrator. Approve wireframes before layout, including the three screen roles, fallback and error states. Run both paths on the test bot and show sharing, repricing, a test administrator proposal, and recovery after restart without re-entry. | Z5, C2–C4, D7, I4, R7 |
| A8 | Major | Make the phases runnable in order. Add runtime and test setup before the first automated tests, and bot wiring before the chat flow. Give each phase a command and a measurable result. Assign the new emulator, fake transport and size report to specific interfaces. | Z2, R1, R6, R9 |
| A9 | Major | Define the test-chat allowlist, administrator reply binding, automatic 14-day retention and single-process capacity. Record the trade-offs of persisted versus synchronous delivery and using both interfaces versus a single interface. Keep the comparison to the current venue flow as a pilot question. | C2, D6, D7, I4, R9 |
| A10 | Minor | Clarify the planned status, role and entity names, document precedence and diagram edges. Show price freshness as its own state. Keep exact wire examples in the contract and mark flexible file boundaries. | Z4, D8, I5, R8 |

## Stage reports

1. [Initial Zoom Out](zoom_out_report.md)
2. [Comprehension](comprehension_report.md) — C1–C4 are the four findings in order.
3. [Design Critique](critic_report.md)
4. [Intermediate Zoom Out](intermediate_zoom_out_report.md)
5. [Implementation Readiness](implementation_readiness_report.md)
