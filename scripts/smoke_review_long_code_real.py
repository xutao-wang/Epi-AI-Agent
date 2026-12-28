#!/usr/bin/env python3.12
"""Verify a long executed NHANES script in the checkpoint, FastAPI, browser and clipboard."""
import hashlib
import os
from pathlib import Path
import shutil
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from epi_agent.protocol import ArtifactRef
from scripts.review_continuation_smoke import QUESTION, main, verify_analysis_review
from scripts.smoke_nhanes_mcp_extraction_real import MODEL, checkpoint_store
from scripts.smoke_nhanes_mcp_only_real import PROMPT_LABEL, identity, record_bindings


def prepare(args, environment, out):
    record_bindings(environment, out)
    # Reuse real CDC files when available, without writing to the operator's cache.
    if os.environ.get("NHANES_MCP_CACHE"):
        root = Path(os.environ["NHANES_MCP_CACHE"])
        for name in ("2017-2018", "listings"):
            if (root / name).is_dir():
                shutil.copytree(root / name, out / "cache" / name, dirs_exist_ok=True)


def requested_analysis(age, sex):
    # An explicit age-by-age audit gives the reviewer a reproducible long program.
    body = [f"age = dataset[{age!r}]", f"sex = dataset[{sex!r}]"]
    for year in range(20, 81):
        body.append(
            f"print('Recorded age {year}', 'participants', int((age == {year}).sum()), "
            f"'male', int(((age == {year}) & (sex == 1)).sum()), "
            f"'female', int(((age == {year}) & (sex == 2)).sum()))"
        )
    body.append("print('Completed age audit', len(dataset))")
    source = "\n".join(body)
    assert len(source) > 8000
    return (
        "Run my exact Python script below on the approved NHANES dataset with the native Python tool. "
        "This is a source fidelity test for a long script. Preserve all 61 explicit age lines and the "
        "final print verbatim in one execution, without replacing them by a loop or shortening the source. "
        "The ages are recorded codes, with 80 including older participants. Report unweighted counts only. "
        "Request result review for that run.\n\n" + source
    )


def exercise(page, conversation, out, stage):
    from playwright.sync_api import expect

    def send(text):
        prompt = page.get_by_label(PROMPT_LABEL)
        expect(prompt).to_be_enabled(timeout=conversation.remaining_ms())
        prompt.fill(text)
        page.get_by_role("button", name="Send", exact=True).click()

    def stored(event, label):
        store = checkpoint_store(conversation.checkpoint, conversation.thread, out / f"{label}.json")
        return store.require(ArtifactRef(**identity(event["artifact"])))

    model = page.get_by_label("Model", exact=True)
    expect(model).to_be_enabled(timeout=conversation.remaining_ms())
    model.select_option(MODEL)
    send(QUESTION)
    conversation.wait_for_thread()
    plan = conversation.wait_review("dataset_plan_review", "plan")["active_interrupt"]
    assert stored(plan, "draft").content["study_id"] == "nhanes-2017-2018"
    page.get_by_role("button", name="All concepts", exact=True).click()
    page.get_by_role("button", name="Approve plan and extract", exact=True).click()
    data = conversation.wait_review("dataset_review", "dataset", after=plan["id"])["active_interrupt"]
    sources = stored(data, "extraction").content["provenance"]["output_column_sources"]

    def column(field):
        name, = [col for col, entry in sources.items() if any(
            ref["column"] == field for ref in entry["source_fields"])]
        return name

    page.get_by_role("button", name="Approve", exact=True).click()
    conversation.wait_done()
    stage("nhanes_dataset_approved")
    send(requested_analysis(column("RIDAGEYR"), column("RIAGENDR")))
    event = conversation.wait_review("analysis_result_review", "analysis")["active_interrupt"]
    run = stored(event, "pending").model_dump(mode="json")
    verify_analysis_review(run, event, identity(data["artifact"]))
    code = run["content"]["specification"]["code"]
    spec = event["view"]["specification"]
    assert len(code) > 8000, len(code)
    assert "Completed age audit" in run["content"]["output_text"]
    assert spec["code_truncated"] is False and spec["code"] == code
    stage("api_matches_executed_source", characters=len(code),
          source_sha256=hashlib.sha256(code.encode()).hexdigest())

    panel = page.get_by_role("region", name="Review analysis results")
    expect(panel).to_be_visible(timeout=conversation.remaining_ms())
    rendered = panel.locator("figure.code-block-python code.code-block-plain-text").text_content()
    assert rendered == code
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=conversation.url)
    page.bring_to_front()
    panel.get_by_role("button", name="Copy code", exact=True).click()
    expect(panel.get_by_role("button", name="Code copied", exact=True)).to_be_visible()
    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied == code
    assert conversation.state()["active_interrupt"] == event
    stage("browser_and_clipboard_match_executed_source")


if __name__ == "__main__":
    main("review_long_code", exercise_callback=exercise, initial_request=QUESTION,
         prepare_environment=prepare, require_empty=True)
