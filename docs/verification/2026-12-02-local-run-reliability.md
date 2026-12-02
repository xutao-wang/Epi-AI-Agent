# Native run reliability verification — December 2, 2026

## Changes and scope

Ported the accepted-user-turn recovery predicate from master-aws commit 86c8540 and the lightweight approval receipt contract from 07d5c8c/9ce1ba7 into native master. State polling cannot start a pristine bootstrap checkpoint. An accepted review now returns HTTP 202 with thread ID, interrupt ID and running status, without an immediate checkpoint read. The compiled client validates that receipt, closes the matching review and resumes normal polling.

Independent review exposed a further timing case: a running checkpoint may temporarily retain the accepted interrupt. The client suppresses only that exact thread/interrupt while running, preserving different and non-running reviews. The acknowledgement guard clears on navigation and checkpoint progression. This uses runtime identities and has no question-specific IDs or matching heuristics.

Routine thread state omits unused tool-execution summaries; bounded durable records remain available directly from the activity store. Existing local identity, API error mappings, saved-state recovery and human approval requirements are preserved.

No browser-cache handling, AWS authentication/executor features, search/PubMed changes, provider configuration changes or AWS deployment are included.

## Regression and build evidence

- Clean native baseline: 183 backend tests passed.
- Before implementation, 12 new backend assertions failed, including first-question HTTP 409, unsolicited empty recovery, post-acceptance state-read failure and unnecessary history reads.
- Browser receipt tests failed against the previous full-state contract. A separate regression reproduced reappearance of the accepted analysis review during a running checkpoint.
- Final native backend suite: 214 passed.
- Final native frontend suite: 19 passed, including valid receipt transition, mismatched identities/status, preserved different and non-running reviews, and ignored late state after navigation.
- TypeScript/Vite production build and source-manifest verification passed. The native bundle was rebuilt, not copied from AWS.
- Independent code review findings were corrected before the real smoke attempts. Browser network timing is used for request latency and POST/GET overlap.

## Dedicated real first-question smoke

Executed scripts/smoke_local_first_message_recovery_real.py once. Result: PASS.

- Production FastAPI factory, compiled native frontend, SQLite/LangGraph and genuine Bedrock Terra inference.
- One browser message POST; 16 genuine concurrent state reads, 12 overlapping the browser network POST interval.
- Exact durable Human question followed by the requested FIRST-MESSAGE-OK response; no unsolicited greeting.
- Terminal done state and matching browser rendering.
- Elapsed: 8.65 seconds.
- Evidence: tmp/local-first-message-real-2026-12-02/ (raw state, checkpoint, browser request/response timings, logs and screenshots).

## Dedicated real approval smoke

Executed scripts/smoke_local_approval_receipt_real.py once. Result: PASS.

- Production native application, genuine Bedrock Terra and Guarded Local Python using the existing acknowledgement.
- Actual standalone calculation print(sum(range(1,11))) produced 55.
- The exact pending analysis artifact/version was displayed for human review and approved through the compiled browser control.
- HTTP 202, 120 bytes, browser-measured network duration 0.010928 seconds.
- Navigation unlocked after receipt; state polling reached done without an interrupt.
- Exact reviewed artifact became active with its recorded approval transition and retained output 55.
- Elapsed: 10.63 seconds.
- Evidence: tmp/local-approval-receipt-real-2026-12-02/ (approval response, raw state/checkpoints, logs and screenshots).

Both smoke attempts used isolated local runtime directories, an external 288-second watchdog and scoped process cleanup. Neither attempt was rerun. These runs verify the two local reliability fixes; they do not constitute a study-analysis benchmark or live Cognito acceptance.
