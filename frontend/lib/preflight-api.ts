/**
 * Client for the Pre-Flight backend (Story 3.1a).
 *
 * Mirrors `backend/brain/meta_planner/preflight.py` exactly. Neither call
 * persists anything or starts a run: the checklist only reads saved grants
 * to pre-check items, and approve returns the approved plan for this run.
 */

import { apiFetch } from "@/lib/api-fetch";
import type { DagBlueprint } from "@/lib/meta-planner-api";
import { readErrorMessage } from "@/lib/settings-api";

export type PreflightItemKind = "file" | "mcp";

/** One file or MCP item on an agent's flight path. Identity is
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
  /** A saved Permission Manager grant of the same kind matches. */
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

/** Derive the per-agent checklist for a blueprint. Writes nothing. */
export async function getPreflightChecklist(
  blueprint: DagBlueprint,
  signal?: AbortSignal
): Promise<PreflightChecklist> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/preflight/checklist`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(blueprint),
    },
    { signal, mutates: false }
  );

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Loading the access checklist failed (${response.status}).`));
  }

  return (await response.json()) as PreflightChecklist;
}

/** Apply per-run decisions and get the approved plan back. Writes nothing. */
export async function approvePreflight(
  blueprint: DagBlueprint,
  decisions: PreflightDecision[],
  signal?: AbortSignal
): Promise<DagBlueprint> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/preflight/approve`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ blueprint, decisions }),
    },
    { signal, mutates: false }
  );

  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Approving access failed (${response.status}).`));
  }

  return (await response.json()) as DagBlueprint;
}
