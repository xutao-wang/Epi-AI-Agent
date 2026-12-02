# Local Run Reliability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to execute the approved two-fix scope with verification checkpoints.

**Goal:** Align native master with the first-question recovery guard and lightweight approval acknowledgement already implemented on master-aws.

**Architecture:** Reuse the accepted-user-turn recovery predicate from 86c8540. Port the strict 202 receipt from 07d5c8c and its matching browser transition from 9ce1ba7, preserving local identity, existing error mappings, and bounded durable provenance. Routine state omits unused tool-execution summaries; the activity store remains available directly.

**Tech Stack:** Python 3.12, FastAPI, LangGraph with SQLite, React, TypeScript, Vitest, Playwright, genuine configured Bedrock inference and native local Python.

## Global Constraints

- User approved exactly these two fixes; exclude browser-cache handling, search/PubMed, Cognito, Docker broker, model changes, and AWS deployment.
- Reuse the existing clean master worktree; no additional worktree is needed.
- Use .venv/bin/python. Preserve all checkpoint data, review requirements, durable activity records, and bounded production-only provenance.
- Each fix receives a dedicated executable real browser smoke, run once with an absolute deadline under 300 seconds and preserved failure evidence. No automatic retry.
- Build frontend before refreshing its source manifest. Do not copy the AWS compiled bundle.

### Task 1: Accepted-turn recovery guard

**Files:** api/runtime.py; tests/test_local_first_message_recovery.py; scripts/smoke_local_first_message_recovery_real.py; shared scripts/local_run_reliability_smoke.py.

**Interfaces:** _should_recover_snapshot(snapshot, status) -> bool; state GET may recover pending nodes only after a durable Human message, accepted user-turn hash, or user event.

- [x] Port tests/test_api_first_message_recovery.py from master-aws, adapting only local create_app identity and credentials.
- [x] Run .venv/bin/python -m pytest -q tests/test_local_first_message_recovery.py; witness bootstrap polling and empty checkpoint assertions fail.
- [x] Port the _should_recover_snapshot function body exactly from master-aws; preserve existing terminal and interrupt checks.
- [x] Run the same tests and require all cases pass, including accepted-turn and fresh-runtime recovery.
- [x] Implement dedicated once-only browser smoke using production api.app:build_application, compiled UI and configured Bedrock. Concurrent genuine GET-state requests must overlap the sole first message POST; verify exact durable Human text, provider usage, no unsolicited assistant, and terminal browser response.

### Task 2: Lightweight approval receipt

**Files:** api/schemas.py; api/server.py; api/runtime.py; frontend/src/types.ts; frontend/src/apiClient.ts; frontend/src/App.tsx; tests/test_local_approval_receipt.py; frontend/src/App.approvalReceipt.test.tsx; scripts/smoke_local_approval_receipt_real.py.

**Interfaces:** ResumeInterruptAccepted(thread_id: str, interrupt_id: str, run_state: Literal["running"] = "running"). POST resume returns HTTP 202 after background execution is accepted and does not call runtime.state.

- [x] Add backend route tests that fail on HTTP 200 or any immediate state read, keep existing 404/409/422 behavior covered, and verify routine state does not read tool history while durable activity remains unchanged.
- [x] Add browser component tests using deferred matching receipt: duplicate decisions remain blocked before response; matching receipt closes review and enables navigation; polling reaches durable completion; mismatching and late receipts cannot overwrite another conversation.
- [x] Run backend and component tests to witness RED against current master.
- [x] Port only the receipt model, successful resume response, routine-state omission, TypeScript receipt return type, and matching local running transition from upstream commits. Retain all existing request validation and thread ownership guards. Suppress only the exact accepted thread/interrupt during a running checkpoint; preserve different or non-running reviews and clear that guard on navigation or checkpoint progression.
- [x] Require backend and component GREEN and run all native tracked regression tests.
- [x] Build with npm --prefix frontend run build, then .venv/bin/python scripts/verify_working_demo_delivery.py --write-build-manifest.
- [x] Run each real smoke once with separate private evidence directories. Approval smoke must execute real standalone Python output 55, present an actual analysis review, click Approve Results, observe matching 202 under 4096 bytes within two seconds, and verify durable completion.

**Delivery:** Commit the verified changes and publish origin/master. Preserve master-aws and its live deployment.
