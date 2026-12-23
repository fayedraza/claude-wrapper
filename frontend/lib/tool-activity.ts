/**
 * Live MCP tool activity (Story 4.1c), as plain text for the task-list row
 * and the canvas card: the call running now, how many were made, server
 * problems, and the servers an agent is using. Never tool inputs or
 * results: those stay in the agent's details.
 */

import { formatDuration } from "@/lib/format";
import type { ActiveToolCall, RunAgentView } from "@/lib/runs-api";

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
  /** Story 4.5, as Pre-Flight labels it: "existing" (your server),
   * "official" (from the app's built-in list), "found" (found online),
   * "custom" (built with FastMCP). */
  origin: "existing" | "found" | "official" | "custom";
}

function originOf(server: NonNullable<RunAgentView["nodes"][number]["mcp_server"]>): ServerInUse["origin"] {
  if (server.origin === "custom") return "custom";
  if (server.origin === "registry") return server.listed && server.official ? "official" : "found";
  return "existing";
}

/** The agent's approved MCP servers, once each by name, less those its
 * current or last call couldn't use (`unavailable_servers`). */
export function serversInUse(agent: RunAgentView): ServerInUse[] {
  const unavailable = agent.unavailable_servers ?? [];
  const names = new Map<string, ServerInUse["origin"]>();
  for (const node of agent.nodes) {
    const server = node.mcp_server;
    if (!server) continue;
    if (unavailable.some((u) => u.server === server.name && u.scope === server.scope)) continue;
    if (!names.has(server.name)) names.set(server.name, originOf(server));
  }
  return [...names].map(([name, origin]) => ({ name, origin }));
}

export interface McpLine {
  /** Shown on the card, e.g. "MCP: github (existing) · calling github ›
   * search_issues". */
  text: string;
  /** The servers only, read as the card's description: it doesn't change
   * as calls start and end. */
  servers: string;
}

/** e.g. "MCP: github (existing), custom-evernote (custom)"; null when it
 * uses no server. Story 4.5: on the task-list row and the canvas card. */
export function serversText(agent: RunAgentView): string | null {
  const servers = serversInUse(agent);
  if (servers.length === 0) return null;
  return `MCP: ${servers.map((s) => `${s.name} (${s.origin})`).join(", ")}`;
}

/** The card's MCP line; null when it uses no server. */
export function mcpLine(agent: RunAgentView): McpLine | null {
  const servers = serversInUse(agent);
  const listed = serversText(agent);
  if (listed === null) return null;
  const names = new Set(servers.map((s) => s.name));
  const calls = activeCalls(agent).filter((call) => names.has(call.server));
  const [first, ...rest] = calls;
  if (!first) return { text: listed, servers: listed };
  const more = rest.length > 0 ? ` +${rest.length} more` : "";
  return { text: `${listed} · calling ${first.server} › ${first.tool}${more}`, servers: listed };
}
