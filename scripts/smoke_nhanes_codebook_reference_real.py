#!/usr/bin/env python3.12
"""Check recovery from an invalid plan reference without a second codebook request."""
import signal

from smoke_nhanes_codebook_batch_real import CYCLE, ToolExecutionError, metadata_session


def main():
    invoke, store = metadata_session(__doc__, ["DEMO_J"])
    study = "nhanes-" + CYCLE
    source = "blackswan-" + CYCLE
    field = dict(source=source, table="DEMO_J")
    plan = dict(study_id=study, goal="Describe participant age in years",
                required_fields=[dict(field, column="SEQN")],
                concepts=[dict(concept_id="age", label="Age", fields=[dict(field, column="RIDAGEYR")])])
    book = invoke("inspection", "nhanes-codebooks", study_id=study, tables=["DEMO_J"],
                  columns=["SEQN", "RIDAGEYR"]).artifacts[0]
    before = store.snapshot()
    malformed = dict(plan, source_codebooks={source: book.id})
    try:
        invoke("wrong-reference", "dbrag-save_dataset_plan", plan=malformed)
    except ToolExecutionError as exc:
        assert exc.recoverable and exc.code == "NHANES_PLAN_UNSUPPORTED"
        assert "source_codebooks" in str(exc) and f"{CYCLE}/DEMO_J" in str(exc)
        assert "Inspect exact CDC codebooks" not in str(exc)
    else:
        raise AssertionError("Wrong reference accepted")
    assert store.snapshot() == before
    saved = invoke("corrected", "dbrag-save_dataset_plan", plan=plan)
    draft = store.require(saved.artifacts[0])
    assert draft.status == "draft" and draft.content["source_codebooks"] == {"DEMO_J": book.id}
    assert len(store.list_artifacts(kind="nhanes_codebook")) == 1
    print("PASS Invalid reference rejected and the original codebook bound to a new draft")


if __name__ == "__main__":
    signal.alarm(280)
    main()
