/**
 * Client for the Pre-Flight backend (Story 3.1a).
 *
 * Mirrors `backend/brain/meta_planner/preflight.py` exactly. The checklist
 * is derived from the plan stored server-side under `plan_id` (Story 3.1b)
 * and only reads saved grants to pre-check items. Decisions are sent with
 * `startRun` (`runs-api.ts`).
 */

import { apiFetch } from "@/lib/api-fetch";
import { readErrorMessage } from "@/lib/settings-api";

export type PreflightItemKind = "file" | "mcp";

/** One file or MCP item an agent needs or could use. Identity is
 * `(agent_id, node_id)`: node ids are only unique within one agent. */
export interface PreflightItem {
  agent_id: string;
  node_id: string;
  kind: PreflightItemKind;
  /** A file path (`file`) or MCP server name (`mcp`). */
  target: string;
  /** A secret-looking file (e.g. `.env`, `*.pem`, under `.ssh/`), or any
   * file outside the project root. */
  sensitive: boolean;
  /** The file resolves outside the project root (absolute path or `..`). */
  outside_project: boolean;
  /** An MCP item the plan didn't name; `target` is a placeholder label. */
  unnamed: boolean;
  /** The plan marked this as needed; false means optional. */
  required: boolean;
  /** A saved Permission Manager grant of the same kind matches. */
  saved_grant: boolean;
  /** The initial checked state: needed items (unless sensitive, outside the
   * project or unnamed) and items matching a saved grant. */
  pre_approved: boolean;
}

export interface PreflightAgentGroup {
  agent_id: string;
  items: PreflightItem[];
}

export interface PreflightChecklist {
  agents: PreflightAgentGroup[];
}

export interface PreflightDecision {
  agent_id: string;
  node_id: string;
  approved: boolean;
}

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

/** Derive the per-agent checklist for a stored plan. Writes nothing. */
export async function getPreflightChecklist(planId: string, signal?: AbortSignal): Promise<PreflightChecklist> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/preflight/checklist`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan_id: planId }),
    },
    { signal, mutates: false }
  );

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Loading the access checklist failed (${response.status}).`));
  }

  return (await response.json()) as PreflightChecklist;
}
