/**
 * Client for the Meta-Planner backend (Story 2.1).
 *
 * Mirrors `backend/brain/meta_planner/models.py` exactly -- these types are
 * the wire contract, not independently designed. Reuses `readErrorMessage`
 * from `settings-api.ts` rather than redefining the error-envelope parsing
 * logic (same precedent `permission-grants-api.ts` follows).
 */

import { apiFetch, LLM_TIMEOUT_MS } from "@/lib/api-fetch";
import type { ServerScope, ServerTool } from "@/lib/preflight-api";
import { readErrorMessage } from "@/lib/settings-api";

/** Story 4.1a: the configured server an `mcp` node uses -- never its
 * configuration. Always server-filled. */
export interface ServerSummary {
  name: string;
  scope: ServerScope;
  tools: ServerTool[];
  tools_truncated?: boolean;
  uses_credentials: boolean;
  /** Story 4.3a: "registry" for a server found online. Story 4.4:
   * "custom" for one this app built with FastMCP. */
  origin?: "existing" | "registry" | "custom";
  /** Story 4.3d/e: a company's own server (its domain), and whether it is
   * on the app's built-in list. */
  official?: string | null;
  listed?: boolean;
}

/** A subtopic node in an agent's context graph (Story 2.2). Execution/
 * telemetry fields (`status`, `telemetry`, `live_stream`, `checkpoint_ref`)
 * are pre-provisioned per AD-2 but always null from the Meta-Planner --
 * the Engine is the sole writer of those, once a run actually executes.
 *
 * Named `ContextGraphNode` (not `Node`) to avoid shadowing the DOM's global
 * `Node` type -- this does not rename the Python `Node` Pydantic model,
 * which has no such collision. */
export interface ContextGraphNode {
  node_id: string;
  topic: string;
  source: "mcp" | "local_docs" | "codebase_file" | "claude_context";
  source_ref: string | null;
  neighbors: string[];
  /** LLM-proposed (Story 2.3): whether this agent actually needs this node
   * (vs. merely supplementary). Used as-is -- unlike `flight_path` below,
   * never overwritten server-side. */
  required: boolean;
  /** Story 4.1a: set on `mcp` nodes from the developer's own servers;
   * missing on plans made before it. */
  mcp_server?: ServerSummary | null;
  status: string | null;
  telemetry: Record<string, unknown> | null;
  live_stream: Record<string, unknown> | null;
  checkpoint_ref: string | null;
}

/** The kind of work an agent does. */
export type TaskType = "coordinate" | "research" | "plan" | "build" | "test" | "review" | "document";

export interface AgentSpec {
  node_id: string;
  parent_id: string | null;
  responsibility: string;
  /** Missing only for agents planned before Story 3.3. */
  task_type?: TaskType | null;
  depends_on: string[];
  nodes: ContextGraphNode[];
  /** Story 2.3, always server-computed: ordered node_ids of this agent's
   * `required` nodes only. */
  flight_path: string[];
  /** Always server-computed (backend `estimate.py`): estimated input plus output tokens for this
   * agent's call. */
  estimated_tokens: number;
  /** Always server-computed (backend `estimate.py`): estimated duration (seconds) of this agent's
   * call. */
  estimated_duration_seconds: number;
  /** Always server-computed (backend `estimate.py`): estimated dollar cost of this agent's call at
   * the configured model's input and output prices. */
  estimated_cost_usd: number;
}

export interface DagBlueprint {
  intent: string;
  agents: AgentSpec[];
  /** Always server-computed (backend `estimate.py`): sum of every agent's own `estimated_tokens`. */
  aggregate_estimated_tokens: number;
  /** Always server-computed (backend `estimate.py`): the longest chain of `estimated_duration_seconds`
   * through `depends_on`, since independent agents run in parallel. */
  aggregate_estimated_duration_seconds: number;
  /** Always server-computed (backend `estimate.py`): sum of every agent's own `estimated_cost_usd`. */
  aggregate_estimated_cost_usd: number;
}

/** Story 3.1b: a decomposed blueprint plus the id it is stored under
 * server-side. The checklist and run start send only `plan_id`; the backend
 * never trusts a blueprint sent back by the browser. */
export interface PlannedBlueprint extends DagBlueprint {
  plan_id: string;
}

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

/** Decompose a submitted intent into a `DagBlueprint` preview, stored
 * server-side under its `plan_id` (24 h). Nothing executes. */
export async function decomposeTask(intent: string, signal?: AbortSignal): Promise<PlannedBlueprint> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/meta-planner/decompose`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ intent }),
    },
    { timeoutMs: LLM_TIMEOUT_MS, signal, mutates: false }
  );

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Decomposing the task failed (${response.status}).`));
  }

  return (await response.json()) as PlannedBlueprint;
}
