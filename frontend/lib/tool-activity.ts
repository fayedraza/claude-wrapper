/**
 * Live MCP tool activity (Story 4.1c), as plain text for the task-list row
 * and the canvas card: the call running now, how many were made, server
 * problems, and the servers an agent is using. Never tool inputs or
 * results: those stay in the agent's details.
 */

import { formatDuration } from "@/lib/format";
import type { ActiveToolCall, RunAgentView, RunView } from "@/lib/runs-api";

/** The calls running now; none unless it is executing. */
export function activeCalls(agent: RunAgentView): ActiveToolCall[] {
  return agent.status === "executing" ? (agent.active_tool_calls ?? []) : [];
}

/** e.g. "Calling github › search_issues… 3s · can make changes · +1 more".
 * "can make changes" when any running call can. `now` is in the backend's
 * clock (ms). */
export function callingText(calls: ActiveToolCall[], now: number): string | null {
  const [first, ...rest] = calls;
  if (!first) return null;
  const started = Date.parse(first.started_at);
  const elapsed = Number.isNaN(started) ? 0 : Math.max(0, (now - started) / 1000);
  const parts = [`Calling ${first.server} › ${first.tool}… ${formatDuration(Math.floor(elapsed))}`];
  if (calls.some((call) => call.can_make_changes)) parts.push("can make changes");
  if (rest.length > 0) parts.push(`+${rest.length} more`);
  return parts.join(" · ");
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** e.g. "3 tool calls (1 error, 1 cancelled)", "1 refused", "1 server
 * problem"; zero parts are left out. */
export function toolCounts(agent: RunAgentView): string[] {
  const calls = agent.tool_calls ?? [];
  const count = (outcome: string) => calls.filter((call) => call.outcome === outcome).length;
  const refused = count("refused");
  const errors = count("error");
  const cancelled = count("cancelled");
  const made = calls.length - refused;
  const problems = (agent.server_problems ?? []).length;
  const parts: string[] = [];
  if (made > 0) {
    const detail = [
      errors > 0 ? plural(errors, "error", "errors") : null,
      cancelled > 0 ? `${cancelled} cancelled` : null,
    ].filter((part): part is string => part !== null);
    parts.push(plural(made, "tool call", "tool calls") + (detail.length > 0 ? ` (${detail.join(", ")})` : ""));
  }
  if (refused > 0) parts.push(`${refused} refused`);
  if (problems > 0) parts.push(plural(problems, "server problem", "server problems"));
  return parts;
}

export interface ServerInUse {
  name: string;
  scope: string;
  /** Story 4.5, as Pre-Flight labels it: "existing" (your server),
   * "official" (from the app's built-in list), "found" (found online),
   * "custom" (built with FastMCP). */
  origin: "existing" | "found" | "official" | "custom";
  /** Story 4.2: you revoked it during the run; shown crossed out. */
  revoked: boolean;
}

function originOf(server: NonNullable<RunAgentView["nodes"][number]["mcp_server"]>): ServerInUse["origin"] {
  if (server.origin === "custom") return "custom";
  if (server.origin === "registry") return server.listed && server.official ? "official" : "found";
  return "existing";
}

/** Story 4.2 review: servers are told apart by name and scope, so a
 * project server with the same name as a revoked one stays live. */
export function serverKey(name: string, scope: string): string {
  return `${scope}\u0000${name}`;
}

/** Story 4.2: the servers revoked during a run, as `serverKey`s. */
export function revokedKeys(run: Pick<RunView, "revocations">): ReadonlySet<string> {
  return new Set((run.revocations ?? []).map((r) => serverKey(r.server, r.scope)));
}

const NONE: ReadonlySet<string> = new Set();

/** The agent's approved MCP servers, once each by name and scope, less
 * those its current or last call couldn't use (`unavailable_servers`).
 * Story 4.2: a server revoked during the run (`revoked`, `serverKey`s)
 * stays, marked revoked. */
export function serversInUse(agent: RunAgentView, revoked: ReadonlySet<string> = NONE): ServerInUse[] {
  const unavailable = agent.unavailable_servers ?? [];
  const found = new Map<string, ServerInUse>();
  for (const node of agent.nodes) {
    const server = node.mcp_server;
    const key = server ? serverKey(server.name, server.scope) : "";
    if (!server || found.has(key)) continue;
    const missing = unavailable.find((u) => u.server === server.name && u.scope === server.scope);
    const isRevoked = revoked.has(key) || missing?.reason_kind === "revoked";
    if (missing && !isRevoked) continue;
    found.set(key, { name: server.name, scope: server.scope, origin: originOf(server), revoked: isRevoked });
  }
  return [...found.values()];
}

/** Whether another server in `servers` has the same name, so its scope
 * must be shown to tell them apart. */
export function sharesName(server: ServerInUse, servers: ServerInUse[]): boolean {
  return servers.some((other) => other.name === server.name && other.scope !== server.scope);
}

/** e.g. "github (existing)", "github (existing, revoked)", or with a
 * same-named server beside it, "github (existing, project scope)". */
export function serverLabel(server: ServerInUse, servers: ServerInUse[] = []): string {
  const scope = sharesName(server, servers) ? `, ${server.scope} scope` : "";
  return `${server.name} (${server.origin}${scope}${server.revoked ? ", revoked" : ""})`;
}

export interface McpLine {
  /** Shown on the card, e.g. "MCP: github (existing) · calling github ›
   * search_issues". */
  text: string;
  /** The servers only, read as the card's description: it doesn't change
   * as calls start and end. */
  servers: string;
  /** Story 4.2: each server, to cross out the revoked ones. */
  list: ServerInUse[];
  /** The running call, e.g. " · calling github › search_issues". */
  calling: string;
}

/** e.g. "MCP: github (existing), custom-evernote (custom)"; null when it
 * uses no server. Story 4.5: on the task-list row and the canvas card. */
export function serversText(agent: RunAgentView, revoked: ReadonlySet<string> = NONE): string | null {
  const servers = serversInUse(agent, revoked);
  if (servers.length === 0) return null;
  return `MCP: ${servers.map((s) => serverLabel(s, servers)).join(", ")}`;
}

/** The card's MCP line; null when it uses no server. */
export function mcpLine(agent: RunAgentView, revoked: ReadonlySet<string> = NONE): McpLine | null {
  const servers = serversInUse(agent, revoked);
  const listed = serversText(agent, revoked);
  if (listed === null) return null;
  // A call names its server only; one live server of that name counts.
  const names = new Set(servers.filter((s) => !s.revoked).map((s) => s.name));
  const calls = activeCalls(agent).filter((call) => names.has(call.server));
  const [first, ...rest] = calls;
  if (!first) return { text: listed, servers: listed, list: servers, calling: "" };
  const more = rest.length > 0 ? ` +${rest.length} more` : "";
  const calling = ` · calling ${first.server} › ${first.tool}${more}`;
  return { text: `${listed}${calling}`, servers: listed, list: servers, calling };
}
