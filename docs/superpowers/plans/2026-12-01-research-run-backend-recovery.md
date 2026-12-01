# Research Run Backend Recovery Implementation Plan

> **For agentic workers:** Use the applicable execution skills task by task. The user narrowed and authorized backend repairs; UI changes are excluded.

**Goal:** Prevent the two traced Yaoan execution failures while retaining exact scope, provenance, and human review.

**Architecture:** Share scoped physical SQL output lineage between validation and metadata persistence. Resolve the unique active quality report for the exact pending dataset and its approved plan/SQL lineage on the server, including recovery from a nonexistent model-supplied report reference. Keep valid explicit references compatible and reject ambiguous, stale, or mismatched reports.

**Tech stack:** Python 3.12, sqlglot 30.6.0, DuckDB, Pydantic, LangGraph, FastAPI, compiled React frontend, Playwright, real Bedrock Terra.

## Constraints

- Worktree: `.worktrees/research-run-recovery`, branch `fix/research-run-recovery`.
- No UI changes and no change to scientific inputs, weights, model, approvals, or repeated-call limits.
- Test each defect before fixing it. Baseline: 29 focused tests passed.
- Dedicated real browser smokes run once, at most five minutes each, preserving failures without automatic retries or production data mutation.

## Task 1 Shared physical output lineage

Files: `db_rag/service/output_lineage.py`, `db_rag/service/output_validation.py`, `epi_agent/db_rag/persistence.py`, `tests/test_research_lineage_recovery.py`.

- [x] Reproduce the recorded medication CTE, repeated-field CASE aggregate, and windowed CTE using DuckDB and the real persistence boundary.
- [x] Assert that validation accepts each allowed query, persistence succeeds, participant counts stay unique, and metadata has exactly one approved physical source.
- [x] Extract the existing value-only normalization and scoped sqlglot lineage into a shared resolver. Preserve support/output permission distinctions and alias/set-operation protections.
- [x] Use that resolver for persistence, mapping normalized physical identities back to exact approved source identities without duplicates.
- [x] Run new tests and existing output-selection, metadata, and scoped persistence checks.

## Task 2 Exact quality report handoff

Files: `epi_agent/db_rag/quality_handoff.py`, `epi_agent/db_rag/reviews.py`, `tests/test_dataset_review_handoff.py`.

- [x] Reproduce the omitted report reference and the historical one-character nonexistent reference in a real LangGraph review interrupt.
- [x] Make report ID/version optional as a pair. Normal review calls identify the pending dataset/version and let the server bind its report.
- [x] Require one active report whose dataset, approved plan, validated SQL, and study identities and versions match exactly in the authorized context.
- [x] Repair only absent references, not a supplied reference that resolves to an incompatible or inactive report. Never fuzzy-match IDs or choose arbitrary latest artifacts.
- [x] Assert that review pauses before activation; approval activates the dataset; nonexistent, stale, ambiguous, mismatched and other-context cases cannot bypass review.
- [x] Run handoff, recovery, output-selection, and approval checks.

## Task 3 Real execution and review

Files: dedicated scripts under `scripts/`, verification record under `docs/verification/`.

- [x] Use the original two researcher questions in separate isolated conversations through real FastAPI and the tracked compiled frontend, with real model and study dependencies.
- [x] Record approvals and preserve tool calls, SQL, analysis artifacts, state, console/backend logs, and screenshots. Require actual analysis output and final requested estimates, not a terminal status alone.
- [x] Keep each feature smoke within 300 seconds and run each once. Preserve and report any failure without rerunning it.
- [x] Request code review of the backend diff, address substantive findings, run required checks, and report the exact verification and deployment boundary.

Execution note: the two original browser runs reached numeric completion, but their original smoke receipts remain FAIL due to a runner lifecycle-status assertion. The assertion was fixed without rerunning either smoke. Separate saved-artifact verification and read-only browser restoration confirmed the results; see docs/verification/2026-12-01-research-run-backend-recovery.md. No UI code changed.
