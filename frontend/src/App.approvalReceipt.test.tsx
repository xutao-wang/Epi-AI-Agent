import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { createApiClient } from "./apiClient";
import type { ApiThreadState, RuntimeOptions } from "./types";

afterEach(cleanup);
const embedding = { profile_id: "unconfigured", profile_label: "Unavailable", provider: "openai",
  index_compatibility: "unconfigured", available: false, retrieval_mode: "lexical_fallback" as const,
  reason_code: "NOT_CONFIGURED", message: "", compatible_study_ids: [], incompatible_study_ids: [] };
const options: RuntimeOptions = {
  defaults: { model_name: "gpt-5.4", temperature: 0.1, top_p: 0.9, max_steps: 4,
    timeout_seconds: 300, db_rag_embedding_model: "disabled", db_rag_reranker_model: "disabled" },
  capabilities: { python_execution: { status: "available", message: "Python available" },
    publication_knowledge: { status: "not_configured", message: "" },
    db_rag_dataset: { status: "not_configured", message: "" } },
  models: [{ id: "gpt-5.4", label: "gpt-5.4", provider: "openai", provider_label: "OpenAI",
    supports_sampling_controls: true, summary: "", initial_output_tokens: 8192,
    automatic_output_token_ceiling: 16384, user_output_token_increment: 8192,
    absolute_output_token_ceiling: 24576, request_timeout_seconds: 120,
    workflow_timeout_seconds: 300, automatic_output_cost: "", incremental_output_cost: "" }],
  embedding_startup_status: embedding,
};
function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
function state(complete = false): ApiThreadState {
  return { thread_id: "thread-1", run: { state: complete ? "done" : "interrupted", steps: 1,
    error: null, error_code: null, user_message: null, started_at: null, updated_at: null },
    conversation: complete ? [{ id: "answer", role: "assistant", text: "Current answer" }] : [],
    activity_runs: [], active_interrupt: complete ? null : { id: "review-1", type: "agent_clarification",
      question: "Which cohort?", reason: "Choose one", options: [{ id: "adult", label: "Adults" }] },
    runtime_settings: null, runtime_settings_locked: false, datasets: [], file_artifacts: [],
    output: {}, diagnostics: {}, embedding_startup_status: embedding };
}
async function awaitingApproval(analysis = false) {
  const receipt = deferred<Response>();
  const nextState = deferred<Response>();
  const pollReplies: Response[] = [];
  const waiting = state();
  if (analysis) {
    waiting.active_interrupt = {
      id: "review-1", type: "analysis_result_review",
      artifact: { id: "analysis-1", kind: "analysis_run", version: 1, expected_status: "pending_review" },
      view: { method: "custom_python", dataset: null, specification: {}, output_text: "55",
        warnings: [], warnings_truncated: false, runtime: {}, tables: [], figures: [], feedback_history: [] },
    };
  }
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/readiness")) return Promise.resolve(json({ status: "ready", release_id: "test" }));
    if (url.endsWith("/runtime/options")) return Promise.resolve(json(options));
    if (url.endsWith("/threads")) return Promise.resolve(json({ thread_id: "thread-1" }));
    if (url.endsWith("/messages")) return Promise.resolve(json(waiting));
    if (url.endsWith("/resume")) return receipt.promise;
    if (url.endsWith("/state")) return pollReplies.length ? Promise.resolve(pollReplies.shift()!) : nextState.promise;
    return Promise.reject(new Error(url));
  });
  render(<App apiClient={createApiClient({ apiBase: "http://api.test", fetchImpl: fetchMock })}
    loadConversationHistory={false} />);
  fireEvent.change(await screen.findByLabelText("Ask a question about your dataset!"), { target: { value: "Analyze adults" } });
  await waitFor(() => expect(screen.getByRole("button", { name: "Send" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  if (!analysis) {
    const adult = await screen.findByRole("radio", { name: "Adults" });
    await waitFor(() => expect(adult).toBeEnabled());
    fireEvent.click(adult);
  }
  const approve = await screen.findByRole("button", { name: analysis ? "Approve Results" : "Continue" });
  await waitFor(() => expect(approve).toBeEnabled());
  fireEvent.click(approve);
  return { receipt, nextState, fetchMock, pollReplies, waiting };
}

describe("native approval acknowledgement", () => {
  it.each([
    ["review-1", "running", false],
    ["review-2", "running", true],
    ["review-1", "interrupted", true],
  ] as const)("projects review %s while checkpoint is %s", async (reviewId, runState, visible) => {
    const { receipt, pollReplies, waiting, fetchMock } = await awaitingApproval(true);
    pollReplies.push(json({ ...waiting, run: { ...waiting.run, state: runState },
      active_interrupt: { ...waiting.active_interrupt!, id: reviewId } }));
    await act(async () => receipt.resolve(json({ thread_id: "thread-1", interrupt_id: "review-1", run_state: "running" }, 202)));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/state"))).toBe(true), { timeout: 2500 });
    await act(async () => Promise.resolve());
    if (visible) {
      expect(screen.getByRole("button", { name: "Approve Results" })).toBeVisible();
    } else {
      expect(screen.queryByRole("button", { name: "Approve Results" })).not.toBeInTheDocument();
    }
  });

  it("blocks duplicate decisions, unlocks navigation on receipt, and polls durable completion", async () => {
    const { receipt, nextState, fetchMock } = await awaitingApproval();
    const resumeCalls = () => fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/resume"));
    expect(resumeCalls()).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Continue" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New conversation" })).toBeDisabled();
    expect(resumeCalls()).toHaveLength(1);
    await act(async () => receipt.resolve(json({ thread_id: "thread-1", interrupt_id: "review-1", run_state: "running" }, 202)));
    expect(screen.queryByRole("button", { name: "Continue" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New conversation" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Cancel run" })).toBeEnabled();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/state"))).toHaveLength(0);
    await act(async () => nextState.resolve(json(state(true))));
    await screen.findByText("Current answer", {}, { timeout: 2500 });
    expect(resumeCalls()).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Cancel run" })).not.toBeInTheDocument();
  });

  it.each([
    { thread_id: "other-thread", interrupt_id: "review-1", run_state: "running" },
    { thread_id: "thread-1", interrupt_id: "other-review", run_state: "running" },
    { thread_id: "thread-1", interrupt_id: "review-1", run_state: "done" },
  ])("keeps the current review when the receipt does not identify accepted work: %j", async (invalid) => {
    const { receipt, nextState, waiting } = await awaitingApproval();
    await act(async () => receipt.resolve(json(invalid, 202)));
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();
    expect(screen.getByText(/Checking your review/)).toBeVisible();
    await act(async () => nextState.resolve(json(waiting)));
    expect(await screen.findByText(/still pending/)).toBeVisible();
    const adult = screen.getByRole("radio", { name: "Adults" });
    expect(adult).toBeChecked();
    expect(adult).toBeEnabled();
    fireEvent.click(adult);
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Cancel run" })).not.toBeInTheDocument();
  });

  it("ignores a late state response after accepted navigation starts a new conversation", async () => {
    const { receipt, nextState, fetchMock } = await awaitingApproval();
    await act(async () => receipt.resolve(json({ thread_id: "thread-1", interrupt_id: "review-1", run_state: "running" }, 202)));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/state"))).toBe(true), { timeout: 2500 });
    fireEvent.click(screen.getByRole("button", { name: "New conversation" }));
    await act(async () => nextState.resolve(json(state(true))));
    expect(screen.queryByText("Current answer")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Ask a question about your dataset!")).toBeEnabled();
  });
});
