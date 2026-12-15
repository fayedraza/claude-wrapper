/**
 * Client for the run backend (Stories 3.1b and 3.2).
 *
 * Mirrors `backend/engine/models.py`. `startRun` applies the Pre-Flight
 * decisions to the stored plan and starts the run; `followRun` receives the
 * run's live updates (the backend serves them from the Redis mirror only).
 */

import { apiFetch } from "@/lib/api-fetch";
import type { ContextGraphNode } from "@/lib/meta-planner-api";
import type { PreflightDecision } from "@/lib/preflight-api";
import { readErrorMessage } from "@/lib/settings-api";

/** Architecture status enum. Only the Engine writes it. */
export type AgentStatus = "waiting_input" | "executing" | "trouble" | "completed" | "cancelled" | "failed";

export const TERMINAL_STATUSES: ReadonlySet<AgentStatus> = new Set(["completed", "cancelled", "failed"]);

export interface RunAgentView {
  agent_id: string;
  responsibility: string;
  depends_on: string[];
  /** The approved context this agent uses. */
  nodes: ContextGraphNode[];
  /** `null` until the agent starts; shown as "planned". */
  status: AgentStatus | null;
  result: string | null;
  error: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  /** Spent on work that was stopped and discarded; never part of the totals
   * above. Output is a lower bound: Claude reports it only at the end. */
  cancelled_input_tokens?: number | null;
  cancelled_output_tokens?: number | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface RunView {
  run_id: string;
  plan_id: string;
  intent: string;
  /** The Claude model every agent in this run uses. */
  model: string;
  /** Where the model was configured (env var, settings file, or default). */
  model_source: string | null;
  status: AgentStatus;
  created_at: string;
  finished_at: string | null;
  /** Why the run ended early when the engine ended it, e.g. a backend restart. */
  error?: string | null;
  agents: RunAgentView[];
}

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

/** Approve & Run: apply per-run decisions to the stored plan and start it. */
export async function startRun(
  planId: string,
  decisions: PreflightDecision[],
  signal?: AbortSignal
): Promise<string> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/runs`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan_id: planId, decisions }),
    },
    { signal }
  );

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Starting the run failed (${response.status}).`));
  }

  return ((await response.json()) as { run_id: string }).run_id;
}

async function postStop(path: string): Promise<void> {
  const response = await apiFetch(`${API_BASE_URL}/api/runs/${path}`, { method: "POST" });
  if (!response.ok) throw new Error(await readErrorMessage(response, `Stopping failed (${response.status}).`));
}

/** Stop one agent now, and cancel everything that depends on it. Resolves
 * once the stop is saved; the new statuses arrive through `followRun`. */
export function stopAgent(runId: string, agentId: string): Promise<void> {
  return postStop(`${encodeURIComponent(runId)}/agents/${encodeURIComponent(agentId)}/stop`);
}

/** Stop every agent that hasn't finished. */
export function stopRun(runId: string): Promise<void> {
  return postStop(`${encodeURIComponent(runId)}/stop`);
}

/** The backend sends something at least every 5 s; silence for this long
 * means the connection is dead even if it never closed. */
export const RUN_STREAM_SILENCE_MS = 20_000;

/**
 * Follow a run's live updates (Server-Sent Events). `onRun` gets the full
 * run now and after every change. Resolves when the backend closes the
 * stream, which it does once the run has finished; rejects with a readable
 * message on failure, or an AbortError when `signal` aborts.
 *
 * Reads the stream with `fetch` rather than `EventSource`, which hides the
 * backend's error message and reconnects after a finished run.
 */
export async function followRun(
  runId: string,
  onRun: (run: RunView) => void,
  signal: AbortSignal
): Promise<void> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (signal.aborted) abort();
  signal.addEventListener("abort", abort, { once: true });

  let silent = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const resetSilenceTimer = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      silent = true;
      controller.abort();
    }, RUN_STREAM_SILENCE_MS);
  };

  try {
    resetSilenceTimer();
    const response = await fetch(`${API_BASE_URL}/api/runs/${encodeURIComponent(runId)}/events`, {
      headers: { Accept: "text/event-stream" },
      cache: "no-store",
      signal: controller.signal,
    });
    if (!response.ok || !response.body) {
      throw new Error(await readErrorMessage(response, `Loading the run failed (${response.status}).`));
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      resetSilenceTimer();
      buffer += decoder.decode(value, { stream: true });
      const messages = buffer.split("\n\n");
      buffer = messages.pop() ?? "";
      for (const message of messages) {
        const event = parseEvent(message);
        if (event?.name === "run") onRun(JSON.parse(event.data) as RunView);
        else if (event?.name === "error") throw new Error((JSON.parse(event.data) as { message: string }).message);
      }
    }
  } catch (error) {
    if (silent && !signal.aborted) throw new Error("The backend stopped sending updates.");
    // fetch reports an unreachable server as a bare TypeError ("Failed to fetch").
    if (error instanceof TypeError) throw new Error("The backend could not be reached.");
    throw error;
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", abort);
    controller.abort();
  }
}

/** One SSE message; `null` for comments (keep-alives). */
function parseEvent(message: string): { name: string; data: string } | null {
  let name = "message";
  let data: string | null = null;
  for (const line of message.split("\n")) {
    if (line.startsWith("event: ")) name = line.slice(7);
    else if (line.startsWith("data: ")) data = line.slice(6);
  }
  return data === null ? null : { name, data };
}

/** True once the run is over: the run itself is terminal or has a
 * `finished_at`, or every agent has reached a terminal status. */
export function isRunFinished(run: RunView): boolean {
  if (TERMINAL_STATUSES.has(run.status) || run.finished_at !== null) return true;
  if (run.agents.length === 0) return false;
  return run.agents.every((agent) => agent.status !== null && TERMINAL_STATUSES.has(agent.status));
}
