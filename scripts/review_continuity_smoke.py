"""Shared live NHANES plan and assertions for the review continuity smokes."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.review_continuation_smoke import main
from scripts.smoke_nhanes_mcp_extraction_real import MODEL, checkpoint_store, record
from scripts.smoke_nhanes_mcp_only_real import PROMPT_LABEL
from scripts.smoke_nhanes_python_extraction_real import prepare_environment

QUESTION = (
    "Using NHANES August 2021–August 2023 only, prepare a dataset with one row per participant "
    "and participant ID (SEQN), age (RIDAGEYR) and sex (RIAGENDR) from DEMO_L. "
    "No filters and no analysis. Show me the plan for approval before extraction."
)


class Review:
    def __init__(self, page, conversation, out, stage):
        self.page = page
        self.conversation = conversation
        self.out = out
        self.stage = stage
        self.approve = self.button("Approve plan and extract")
        self.posts = []
        page.set_default_timeout(15_000)

    def button(self, name):
        return self.page.get_by_role("button", name=name, exact=True)

    def capture(self, name):
        (self.out / f"{name}.txt").write_text(self.page.locator("body").inner_text(), encoding="utf-8")
        self.page.screenshot(path=str(self.out / f"{name}.png"), timeout=3000)

    def catalog(self, name, model):
        options = self.conversation.get("/api/runtime/options").json()
        record(self.out / f"{name}-options.json", options)
        assert [(item["provider"], item["id"]) for item in options["models"]] == [("bedrock", model)]
        return options["models"][0]

    def open_plan(self):
        from playwright.sync_api import expect

        self.catalog("initial", MODEL)
        page, conversation = self.page, self.conversation
        expect(page.get_by_label("Model", exact=True)).to_have_value(MODEL, timeout=15_000)
        page.get_by_label(PROMPT_LABEL).fill(QUESTION)
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/messages"),
                                  timeout=min(50_000, conversation.remaining_ms())) as message:
            self.button("Send").click()
        assert message.value.ok, message.value.status
        conversation.wait_for_thread()
        answered = set()

        def pending():
            state = conversation.state()
            conversation.check_run(state)
            assert state["run"]["state"] != "done", "The agent completed without a plan review"
            interrupt = state["active_interrupt"]
            return state if interrupt and interrupt["id"] not in answered else None

        while True:
            state = conversation.wait_until(pending, "NHANES review")
            review = state["active_interrupt"]
            if review["type"] != "agent_clarification":
                break
            record(self.out / f"clarification-{len(answered)}.json", state)
            page.get_by_role("radio", name="Let the agent decide", exact=True).check()
            with page.expect_response(lambda r: r.url.endswith(f"/{review['id']}/resume")) as decision:
                self.button("Continue").click()
            assert decision.value.status == 202, decision.value.status
            answered.add(review["id"])

        record(self.out / "plan.json", state)
        assert state["model_name"] == MODEL and review["type"] == "dataset_plan_review"
        assert review["view"]["cycles"] == ["2021-2023"]
        self.plan = review
        self.path = conversation.thread_path(f"/interrupts/{review['id']}/resume")
        self.button("All concepts").click()
        expect(self.approve).to_be_enabled()
        self.capture("plan")
        self.stage("plan_opened", plan_id=review["artifact"]["id"], review_id=review["id"])

        def track(request):
            if request.method == "POST" and request.url.endswith(self.path):
                self.posts.append(request.post_data_json)
                record(self.out / "review-posts.json", self.posts)

        page.on("request", track)

    def submit(self, status=202):
        with self.page.expect_response(lambda r: r.url.endswith(self.path)) as response:
            self.approve.click()
        result = response.value
        payload = result.json()
        record(self.out / f"resume-{len(self.posts)}.json", {"status": result.status, "body": payload})
        assert result.status == status, result.status
        if status == 202:
            assert payload["interrupt_id"] == self.plan["id"] and payload["thread_id"] == self.conversation.thread
        return payload

    def verify_dataset(self, model=MODEL):
        from playwright.sync_api import expect

        conversation = self.conversation
        state = conversation.wait_review("dataset_review", "dataset", after=self.plan["id"])
        assert state["model_name"] == model and state["model_available"] and not state["model_replacement_required"]
        dataset = state["active_interrupt"]
        assert dataset["view"]["dimensions"]["rows"] > 0
        expect(self.page.get_by_role("region", name="Review extracted dataset")).to_be_visible(timeout=15_000)
        expect(self.button("Approve")).to_be_enabled(timeout=15_000)
        expect(self.approve).to_have_count(0)
        store = checkpoint_store(conversation.checkpoint, conversation.thread, self.out / "dataset-checkpoint.json")
        approved, = [p for p in store.list_artifacts(kind="dataset_plan") if p.status == "approved"]
        assert approved.provenance["supersedes"] == self.plan["artifact"]["id"]
        subset, = store.list_artifacts(kind="subset")
        assert subset.id == dataset["artifact"]["id"] and subset.status == "pending_review"
        assert subset.content["provenance"]["nhanes_mcp"]["plan_id"] == approved.id
        self.stage("one_dataset_awaits_review", dataset_id=subset.id, current_model=model)
        return dataset


def run(name, exercise, *, replacement=None):
    """Use the existing private, single-attempt browser watchdog and production factory."""
    api_environment = None

    def prepare(args, environment, out):
        nonlocal api_environment
        assert (ROOT / "frontend/dist/index.html").is_file(), "Build the production frontend first"
        assert (args.environment_root / ".env").is_file() and environment.get("BEDROCK_API_KEY")
        assert environment.get("REPORT_AGENT_GUARDED_PYTHON_ACKNOWLEDGED") == "1"
        allowed = {part.strip() for part in environment["BEDROCK_ALLOWED_MODELS"].split(",")}
        assert MODEL in allowed and (not replacement or replacement in allowed and replacement != MODEL)
        prepare_environment(args, environment, out)
        environment.update(BEDROCK_ALLOWED_MODELS=MODEL, REPORT_AGENT_MAINTENANCE_FILE=str(out / "maintenance"))
        api_environment = environment

    def drive(page, conversation, out, stage, restart_api):
        def retire_model():
            assert replacement and api_environment is not None
            api_environment["BEDROCK_ALLOWED_MODELS"] = replacement
            stage("api_restarted_with_new_catalog", **restart_api())

        review = Review(page, conversation, out, stage)
        if replacement:
            exercise(review, retire_model)
        else:
            exercise(review)

    main(name, exercise_callback=drive, initial_request=QUESTION, prepare_environment=prepare,
         with_restart=True, require_empty=True)
