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

/** Story 4.1a: one tool of a configured MCP server. */
export interface ServerTool {
  name: string;
  description: string;
  /** True unless the tool declares itself read-only. */
  can_make_changes: boolean;
}

/** Where a configured MCP server is set up in Claude Code. */
export type ServerScope = "project" | "local" | "user" | "managed";

/** A configured server's status (backend `dynamic_tools/models.py`). */
export type ServerStatus =
  | "available"
  | "not_approved"
  | "blocked"
  | "missing_env"
  | "invalid_config"
  | "unsupported"
  | "failed"
  | "not_checked";

/** A planned server, re-checked against the config when the checklist is built. */
export type PlannedServerStatus = "available" | "no_longer_configured" | "no_longer_approved";

/** A configured server the plan doesn't use. */
export interface OtherServer {
  name: string;
  scope: ServerScope;
  status: ServerStatus;
  /** Plain words, scrubbed of credentials. */
  reason: string | null;
}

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
  /** Story 4.1a, MCP items from the developer's own configuration only
   * (null for files and for plans made before it), e.g. "existing: your
   * server". Never the server's configuration. */
  /** The explicit marker for an MCP item from the developer's own config. */
  configured_server?: boolean;
  source_label?: string | null;
  scope?: ServerScope | null;
  status?: PlannedServerStatus | null;
  tools?: ServerTool[];
  /** The server had more tools than were listed. */
  tools_truncated?: boolean;
  /** The server's configuration has env or headers. */
  uses_credentials?: boolean;
  /** A saved grant has this name, but the server comes from the project's
   * .mcp.json, so the grant doesn't pre-approve it. */
  grant_name_only?: boolean;
}

export interface PreflightAgentGroup {
  agent_id: string;
  items: PreflightItem[];
}

export interface PreflightChecklist {
  agents: PreflightAgentGroup[];
  /** Story 4.1a: configured servers the plan doesn't use. */
  other_servers?: OtherServer[];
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
