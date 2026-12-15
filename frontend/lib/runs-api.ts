/**
 * Client for the run backend (Story 3.1b).
 *
 * Mirrors `backend/engine/models.py`. `startRun` applies the Pre-Flight
 * decisions to the stored plan and starts the run; `getRun` reads the run's
 * status list (the backend serves it from the Redis mirror only).
 */

import { apiFetch } from "@/lib/api-fetch";
import type { PreflightDecision } from "@/lib/preflight-api";
import { readErrorMessage } from "@/lib/settings-api";

/** Architecture status enum. Only the Engine writes it. */
export type AgentStatus = "waiting_input" | "executing" | "trouble" | "completed" | "cancelled" | "failed";

export const TERMINAL_STATUSES: ReadonlySet<AgentStatus> = new Set(["completed", "cancelled", "failed"]);

export interface RunAgentView {
  agent_id: string;
  responsibility: string;
  depends_on: string[];
  /** `null` until the agent starts; shown as "planned". */
  status: AgentStatus | null;
  result: string | null;
  error: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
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

/** Read a run's current status list. */
export async function getRun(runId: string, signal?: AbortSignal): Promise<RunView> {
  const response = await apiFetch(`${API_BASE_URL}/api/runs/${encodeURIComponent(runId)}`, {}, { signal });

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Loading the run failed (${response.status}).`));
  }

  return (await response.json()) as RunView;
}

/** True once the run is over: the run itself is terminal or has a
 * `finished_at`, or every agent has reached a terminal status. */
export function isRunFinished(run: RunView): boolean {
  if (TERMINAL_STATUSES.has(run.status) || run.finished_at !== null) return true;
  if (run.agents.length === 0) return false;
  return run.agents.every((agent) => agent.status !== null && TERMINAL_STATUSES.has(agent.status));
}
