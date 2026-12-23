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
export type ServerScope = "project" | "local" | "user" | "managed" | "run";

/** Story 4.3a: a credential a server found online needs. Never a value. */
export interface SetupNeed {
  name: string;
  description: string;
  /** Passed as an environment variable or an HTTP header. */
  kind: "env" | "header";
  /** Story 4.3f: may be left empty (an app's client secret). */
  optional?: boolean;
}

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
  /** Story 4.3a: a server found in the MCP Registry, never pre-approved. */
  found_server?: boolean;
  /** The missing capability it was found for. */
  capability?: string | null;
  /** The planner's reason, or "No further reason given". */
  reason?: string | null;
  /** What the registry says it does (cleaned and capped). */
  description?: string | null;
  publisher?: string | null;
  repo_url?: string | null;
  version?: string | null;
  /** "Runs on your machine (npm)" or "Hosted at <host>". */
  runs?: string | null;
  runs_locally?: boolean | null;
  setup_needs?: SetupNeed[];
  /** The host a hosted found server sends tool requests to. */
  host?: string | null;
  /** What pinning its version does and doesn't fix. */
  version_note?: string | null;
  /** The organisation's policy denies it: it can't be ticked. */
  blocked_by_policy?: boolean;
  /** Story 4.3d: an official server (its registry namespace is the domain
   * it is hosted on): the domain, and "official · hosted by <domain>",
   * shown in place of the trust line. */
  official?: string | null;
  official_line?: string | null;
  /** The planner's pick among the servers found for this capability, and
   * its one-sentence reason. */
  recommended?: boolean;
  recommendation?: string | null;
  /** Another server for the same capability: the recommended item's
   * node_id. Shown collapsed after it. */
  alternative_of?: string | null;
  /** It signs you in (Story 4.3e), or asked for a sign-in when listed
   * (4.3d). Story 4.3f: it can be ticked; `sign_in_warning` says what
   * you'll be asked for during the run, and `sign_in_note` is a
   * registry-only server's "Needs a <domain> sign-in". */
  needs_sign_in?: boolean;
  sign_in_note?: string | null;
  sign_in_warning?: string | null;
  /** Story 4.3e, a server from the app's built-in list: what it needs from
   * you ("Needs a Slack sign-in"), and where to sign up (https, from the
   * list). */
  access_need?: string | null;
  signup_url?: string | null;
  /** The other services considered for this capability that have no
   * official MCP server (`checked` false: that couldn't be checked). */
  without_official?: OtherService[];
  /** A community server a plan from before holds: it can't be ticked. */
  not_offered?: boolean;
  not_offered_note?: string | null;
  /** Story 4.4: a custom server this app built with FastMCP, never
   * pre-approved. `source_label` is "custom: built with FastMCP" and
   * `source_detail` "calls <host>"; `tools` are its spec's. `key_note` says it asks for an API
   * key during the run, `how_to_get` how to get one, `signup_url` (https)
   * where. `falls_short`: why one of your own servers was passed over. */
  custom_server?: boolean;
  key_note?: string | null;
  how_to_get?: string | null;
  falls_short?: string | null;
  /** Story 4.5: what follows `source_label` on the same line ("calls
   * <host>" for a custom server). */
  source_detail?: string | null;
  /** Story 4.6, "Test it" on a custom server: each tool's params (the
   * form "Try a tool" builds) and the MCP Inspector command to copy. */
  try_tools?: TryTool[];
  inspector?: InspectorInfo | null;
}

/** Story 4.6: one input of a custom server's tool. `description` is
 * model-written: shown as text. */
export interface TryParam {
  name: string;
  type: "string" | "integer" | "number" | "boolean";
  location: "path" | "query" | "body";
  required: boolean;
  description: string;
}

/** Story 4.6: one tool of a custom server, as "Try a tool" shows it. */
export interface TryTool {
  name: string;
  description: string;
  method: string;
  can_make_changes: boolean;
  params: TryParam[];
}

/** Story 4.6: a command to copy and run in your own terminal (the backend
 * never runs it). */
export interface InspectorInfo {
  folder: string;
  python: string;
  command: string;
  notes: string[];
}

/** Story 4.6: what trying a tool returned, as plain text. */
export interface CustomTryResult {
  ok: boolean;
  text: string;
}

/** Story 4.3e: a service considered that has no official MCP server. */
export interface OtherService {
  title: string;
  /** False when whether it has one couldn't be checked. */
  checked: boolean;
}

/** Story 4.3e: a capability with no official MCP server. Story 4.4: shown
 * only when no custom server was built for it (`note` says why); it can't
 * be ticked. */
export interface CustomServer {
  need: string;
  service: string;
  title: string;
  named: boolean;
  /** "custom: <Title or service>". */
  label: string;
  note: string;
  reason: string;
  /** The other services considered, which have no official server either. */
  without_official: OtherService[];
  /** Story 4.4: why one of your own servers was passed over for it. */
  falls_short?: string | null;
}

export interface PreflightAgentGroup {
  agent_id: string;
  items: PreflightItem[];
}

export interface PreflightChecklist {
  agents: PreflightAgentGroup[];
  /** Story 4.1a: configured servers the plan doesn't use. */
  other_servers?: OtherServer[];
  /** Story 4.3a: what planning's MCP Registry search came to. */
  registry_notes?: string[];
  /** Story 4.3e: capabilities with no official server (placeholders). */
  custom_servers?: CustomServer[];
}

export interface PreflightDecision {
  agent_id: string;
  node_id: string;
  approved: boolean;
  /** Story 4.3a, a found server listed in Pre-Flight: the tools ticked. */
  tools?: string[];
}

/** Story 4.4: a custom server's validated tool spec, read only. */
export interface CustomSpecView {
  server: string;
  host: string;
  /** spec.json as text. */
  spec: string;
}

/** Story 4.3a: what ticking a found server lists. */
export interface FoundTools {
  /** listed; needs_setup (not started before the run); blocked; failed;
   * needs_sign_in (an official server that signs you in during the run;
   * Story 4.3f: it stays ticked, and `reason` says what you'll be asked
   * for). */
  status: "listed" | "needs_setup" | "blocked" | "failed" | "needs_sign_in";
  tools: ServerTool[];
  tools_truncated: boolean;
  reason: string | null;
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

/** Story 4.3a: ticking a found server approves running it. A keyless one is
 * started from the plan's stored install spec, its tools listed, and
 * stopped. Aborting (unticking) cancels the listing and stops it. */
export async function listFoundTools(
  planId: string,
  agentId: string,
  nodeId: string,
  signal?: AbortSignal
): Promise<FoundTools> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/preflight/found-tools`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan_id: planId, agent_id: agentId, node_id: nodeId }),
    },
    { signal, mutates: false, timeoutMs: 60_000 }
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Listing its tools failed (${response.status}).`));
  }
  return (await response.json()) as FoundTools;
}

/** Story 4.4: "View spec" -- a custom server's validated spec.json, from
 * the stored plan. Read only. */
export async function getCustomSpec(
  planId: string,
  agentId: string,
  nodeId: string,
  signal?: AbortSignal
): Promise<CustomSpecView> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/preflight/custom-spec`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan_id: planId, agent_id: agentId, node_id: nodeId }),
    },
    { signal, mutates: false }
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Loading its spec failed (${response.status}).`));
  }
  return (await response.json()) as CustomSpecView;
}

/** Story 4.6: "Run it" -- the backend starts the custom server from the
 * plan's stored spec, calls this one tool and stops it (30 s at most).
 * `key` is used for this call only: never stored or returned. */
export async function tryCustomTool(
  planId: string,
  server: string,
  tool: string,
  args: Record<string, unknown>,
  key: string | null,
  signal?: AbortSignal
): Promise<CustomTryResult> {
  const response = await apiFetch(
    `${API_BASE_URL}/api/preflight/custom-try`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan_id: planId, server, tool, arguments: args, ...(key ? { key } : {}) }),
    },
    // It makes a request to the API: a timeout may come after it was sent.
    { signal, mutates: true, timeoutMs: 45_000 }
  );
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, `Trying the tool failed (${response.status}).`));
  }
  return (await response.json()) as CustomTryResult;
}
