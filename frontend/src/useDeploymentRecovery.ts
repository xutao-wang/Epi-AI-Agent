import { useEffect, useEffectEvent, useRef, useState } from "react";
import { ApiError, type ApiClient } from "./apiClient";
import type { ApiThreadState, RuntimeOptions } from "./types";

interface Pause {
  reason: "maintenance" | "connection" | "refresh";
  reviewId?: string;
}

export function needsReconciliation(error: unknown) {
  if (error instanceof ApiError) {
    const code = (error.detail as { code?: string } | undefined)?.code;
    return error.status >= 500 || error.status === 408 ||
      code === "MODEL_REPLACEMENT_REQUIRED" || code === "MODEL_REPLACEMENT_INVALID";
  }
  // Fetch rejection, timed out request, or a truncated acceptance receipt.
  return error instanceof TypeError || error instanceof DOMException || error instanceof SyntaxError;
}

/**
 * Observe public readiness independently of the run poll (which stops for
 * human input). Recover with reads only. The client never replays a POST.
 */
export function useDeploymentRecovery(
  client: ApiClient,
  threadId: string | null,
  mutationPending: boolean,
  onRefresh: (options: RuntimeOptions, state: ApiThreadState | null, reviewId?: string) => void,
) {
  const [pause, setPause] = useState<Pause | null>(null);
  const [problem, setProblem] = useState("");
  const release = useRef<string | null>(null);
  const refreshed = useEffectEvent(onRefresh);

  function reconcile(error: unknown, reviewId?: string) {
    const reason = error instanceof ApiError && error.status === 503
      ? "maintenance" : "connection";
    setPause({ reason, reviewId });
  }

  useEffect(() => {
    if (pause && mutationPending) return;
    let cancelled = false;
    let timer: number;
    let controller: AbortController;
    let failures = 0;

    async function check() {
      controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 12_000);
      try {
        const current = await client.getReadiness(controller.signal);
        if (cancelled) return;
        if (current === null) {
          if (pause?.reason !== "maintenance") {
            setPause({ ...pause, reason: "maintenance" });
          }
        } else if (pause) {
          const [options, state] = await client.refreshWorkspace(threadId, controller.signal);
          if (cancelled) return;
          if (threadId && state?.thread_id !== threadId) {
            throw new ApiError(409, "Conversation changed");
          }
          // A request may still be building the graph before a runner or
          // checkpoint reflects the decision. Keep reading until it settles.
          if (state?.review_submission_pending) return;
          release.current = current;
          refreshed(options, state, pause.reviewId);
          setProblem("");
          setPause(null);
        } else if (release.current && current !== release.current) {
          setPause({ reason: "refresh" });
        } else {
          release.current = current;
        }
        failures = 0;
      } catch (error) {
        if (cancelled) return;
        failures++;
        if (pause && !needsReconciliation(error)) {
          setProblem(error instanceof ApiError && [401, 403].includes(error.status)
            ? "Sign in again to check this conversation."
            : "Could not verify the saved conversation. You can reopen it from history.");
        } else if (!pause && needsReconciliation(error)) {
          setPause({ reason: "connection" });
        }
      } finally {
        window.clearTimeout(timeout);
        if (!cancelled) {
          timer = window.setTimeout(check, pause ? Math.min(15000, 1500 * 2 ** failures) : 4000);
        }
      }
    }

    if (pause) void check();
    else timer = window.setTimeout(check, 4000);
    return () => {
      cancelled = true;
      controller?.abort();
      window.clearTimeout(timer);
    };
  }, [client, threadId, pause, mutationPending]);

  return { pause, problem, reconcile };
}
