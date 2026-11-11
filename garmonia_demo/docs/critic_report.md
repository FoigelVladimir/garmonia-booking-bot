# Design Critique

- **D1 Major, lines 21, 42 and 65.** Bind the repricing offer to the quote and session. The customer accepts any changed total or paid line items, then confirms sending the resulting revision in a separate action.
- **D2 Major, lines 66 and 94.** Treat an expired send lease after a possible network call as uncertain. Provide an authorized recovery control that works when no card arrived. Separate definite temporary failure from an unknown outcome.
- **D3 Major, lines 64–70.** Verify sender and message binding before replay, then return identical completed requests before checking the expected revision. Reject a reused operation key with changed input. Use quote revision as well as session revision to prevent cross-message overwrites.
- **D4 Major, lines 64–70.** Enforce one active inquiry per quote across nonces and revisions. Replace atomically after explicit consent, invalidate pending sends where possible and prevent a late send result from reviving a superseded or cancelled inquiry.
- **D5 Major, line 68.** Protect the 15-second answer window with a short local operation, bounded waits and replies before message edits or delivery. Cover retry and status recovery when polling or replies fail.
- **D6 Major, lines 46–84.** Summarize failure modes, access, privacy, retention and the scale limits of the single-process architecture. Compare persisted delivery with synchronous sends and compare the dual client path with button-only and widget-only approaches.
- **D7 Major, lines 15, 21, 66 and 82.** Use observable demo tasks. Clarify that Telegram accepting the card marks delivery, and the administrator claiming it marks review. Comparative improvement remains a pilot question.
- **D8 Minor, lines 35, 48–70.** Use planned wording, consistent role and entity names, and a diagram with separate pricing and storage branches. List price freshness as its own state and remove repeated explanations of manual availability checks.
