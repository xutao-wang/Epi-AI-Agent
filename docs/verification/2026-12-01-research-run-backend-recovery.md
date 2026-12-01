# Backend recovery for the two Yaoan research questions

December 1, 2026. Backend changes only. No frontend or UI status behavior was
changed, and no production deployment was performed for this repair.

## Causes and repairs

The medication extraction used valid CTE and CASE aggregate SQL. Output
validation traced it correctly, but persistence used a separate flat resolver
that counted zero sources for CTE aliases or counted the same physical drug
field twice. Both reached the same metadata exception. The xw488 rerun also
encountered that exception three times and subsequently recovered; successful
completion did not establish that the defect was absent.

Validation and persistence now share scoped value lineage. Persistence supplies
the full catalog schema, including join and support columns, and maps the
result back to exact approved source identities. Repeated occurrences of the
same field collapse to one identity. Unknown, ambiguous, and unapproved sources
remain rejected. SQL expressions are retained in output provenance.

The COPD extraction and quality inspection had succeeded. The model dropped
one character from the returned report ID, then repeated the unavailable ID.
Normal review calls now omit the report reference; the server selects the
unique active report for the exact dataset, approved plan, validated SQL, and
study versions in the authorized artifact store. A nonexistent supplied ID can
use that same exact binding. Existing incompatible, stale, or inactive explicit
references remain rejected. Multiple matches require an explicit reference.
Human approval is still required to activate the dataset.

No retry limit, repeated-call guard, scientific question, weighting choice, or
approval requirement was weakened to obtain completion.

## Regression and review evidence

- Seven expected pre-fix failures were reproduced: four historical SQL shapes,
  omitted and mistyped report references, and ambiguous report handling.
- Independent code review identified an additional unqualified-column join
  case. Its regression failed before the complete catalog schema was supplied
  and passed afterward.
- The combined focused suite covers metadata, SQL permissions, exact source
  lineage, report matching, stale references, restored stores, approval gates,
  existing tool recovery, catalog behavior, and plan validation.
- Final combined run: **125 tests passed**. The compiled frontend manifest
  remained consistent, and Python smoke scripts compiled successfully.
- Independent follow-up review found no remaining production-code issue.

## Original input browser executions

Both dedicated scripts ran once with real FastAPI, the tracked compiled
frontend, real Bedrock GPT-5.6 Terra, real Cohere retrieval, NHANES package 0.4.0,
and Guarded Local Python. Each used isolated test data and checkpoints and
finished within two minutes. Cognito and the hosted Docker broker were not
exercised by these local runs.

The exact original question SHA256 values were:

- Cholesterol: `daa3be12c9c33e7f377c42785c0b69a6486997a659085a314a08f140ac055d26`.
- COPD: `394d9768d24dbc10d826949e07123d6f114f61ff0e75d401d62670dc8bda3f4c`.

Both completed dataset-plan, dataset, and analysis-result review and reached
final numerical answers. The normal dataset-review calls supplied only the
dataset ID and version. Neither trace contains `DATASET_PERSISTENCE_FAILED`,
`ARTIFACT_NOT_FOUND`, or `REPEATED_TOOL_CALL_REJECTED`.

| Case | Captured participants | Executed estimate | Executed 95% interval |
| --- | --- | --- | --- |
| Cholesterol, unweighted age/sex adjusted OLS | 4,937 | -31.0042315883 mg/dL | -34.7639382419 to -27.2445249348 mg/dL |
| COPD, age/sex adjusted survey logistic regression | 2,771 | OR 24.3647445998 | 13.9342387591 to 42.6030291053 |

The cholesterol model choice was made by the agent for this prompt. This fix
does not impose survey weighting or claim equivalence to a differently weighted
earlier analysis. Offline independent refits of the captured analytic data
reproduced these values and matched the native output and final answers. This
checks the computations on the captured populations; it is not a full
independent source and cohort audit.

## Preserved smoke assertion failures

Both original smoke receipts remain **FAIL**. After the real workflows had
completed, the runner incorrectly expected an approved analysis artifact to
have status `approved`; the real approval lifecycle stores status `active` with
an `analysis-request_result_review` approval transition. The assertion failed
after 101.47 seconds for cholesterol and 115.56 seconds for COPD. The runner
has been corrected to check the actual status and its approval transition.

Neither dedicated smoke was rerun. Separate post-run artifact verification
checked the saved state, approvals, numerical output, and independent refits.
A read-only browser inspection reopened the same completed conversations and
captured their final rendered answers. It submitted no prompt or review action;
inference-call counts remained 20 to 20 and 23 to 23. This follow-up evidence
does not relabel or replace the original failed smoke receipts.

Ordinary repairable validation errors occurred in both traces. Cholesterol also
recovered from generated Python that could not convert a missing value to an
integer. These were preserved and are not the two terminal failure mechanisms
addressed by this patch. The evidence establishes successful completion of
these two runs, not failure-free behavior for every future model response.

## Artifacts

The worktree's `tmp/medication-lineage-real-2026-12-01/` and
`tmp/quality-handoff-real-2026-12-01/` retain the original receipts, raw
checkpoints, backend logs, review decisions, failure screenshots and traces,
restored screenshots, final answers, and `post-run-artifact-review.json`.
`restoration-receipt.json` records unchanged inference counts. The private
`tmp/verify_saved_research_runs.py` and `tmp/inspect_completed_research_runs.py`
record how the follow-up checks were performed without resubmission.
