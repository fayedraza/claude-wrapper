import type { ReactNode } from "react";

import type { ContextGraphNode } from "@/lib/meta-planner-api";
import type { AgentStatus, EnteredNode } from "@/lib/runs-api";

/** Story 3.4: where a running (or finished) agent has been on its path. */
export interface FlightProgress {
  status: AgentStatus | null;
  /** When it started; null if it never ran (e.g. cancelled before starting). */
  startedAt: string | null | undefined;
  currentNode: string | null | undefined;
  enteredNodes: EnteredNode[] | null | undefined;
}

interface AgentContextGraphProps {
  nodes: ContextGraphNode[] | null | undefined;
  /** Story 2.3: this agent's server-computed flight path -- ordered
   * node_ids of its required nodes only. Used here purely to render a
   * numbered badge per path node; the path itself is never recomputed
   * client-side. */
  flightPath?: string[] | null;
  /** Story 3.4: the nodes the agent reported entering. Without it (a plan
   * not yet run), only the plan is shown. */
  progress?: FlightProgress;
}

type NodeState = "current" | "stopped" | "passed" | "upcoming" | "not_reported";

// The state is always in words; the style only repeats it.
const STATE_STYLES: Record<NodeState, { label: string; card: string; tag: string }> = {
  current: {
    label: "Working from this now",
    card: "border-status-executing ring-2 ring-status-executing/40 dark:border-status-executing-dark dark:ring-status-executing-dark/40",
    tag: "bg-status-executing/13 text-[#1D6FA0] dark:text-status-executing-dark",
  },
  stopped: {
    label: "Stopped here",
    card: "border-status-cancelled dark:border-status-cancelled-dark",
    tag: "bg-status-cancelled/16 text-[#55536B] dark:text-status-cancelled-dark",
  },
  passed: {
    label: "Passed",
    card: "border-black/10 opacity-75 dark:border-white/10",
    tag: "bg-status-completed/14 text-[#1F7A45] dark:text-status-completed-dark",
  },
  upcoming: {
    label: "Not reached yet",
    card: "border-dashed border-black/15 dark:border-white/15",
    tag: "bg-black/5 text-text2 dark:bg-white/10 dark:text-text2-dark",
  },
  not_reported: {
    label: "Not reported",
    card: "border-dashed border-black/15 dark:border-white/15",
    tag: "bg-black/5 text-text2 dark:bg-white/10 dark:text-text2-dark",
  },
};

interface Traversal {
  /** None when the agent hasn't started: show the plan only. */
  stateOf: (nodeId: string) => NodeState | null;
  /** The order the agent entered nodes in, repeats included. */
  sequence: string[];
  current: string | null;
  finished: boolean;
}

/** Where the agent has been, or null to show the plan only: no progress
 * given, a run from before Story 3.4 (no planned path), or an agent that
 * never started. */
function traversal(
  progress: FlightProgress | undefined,
  nodeIds: Set<string>,
  flightPath: string[],
): Traversal | null {
  if (!progress || progress.status === null || flightPath.length === 0) return null;
  const sequence = (progress.enteredNodes ?? []).map((e) => e.node_id).filter((id) => nodeIds.has(id));
  if (!progress.startedAt && sequence.length === 0) return null;
  const finished = progress.status === "completed" || progress.status === "cancelled" || progress.status === "failed";
  const last = sequence.length > 0 ? sequence[sequence.length - 1] : null;
  // Only a node this agent was given can be current.
  const reported = progress.currentNode && nodeIds.has(progress.currentNode) ? progress.currentNode : null;
  // Completed: nothing is current. Stopped or failed: where it was.
  const current = progress.status === "completed" ? null : (reported ?? last);
  const entered = new Set(sequence);
  return {
    sequence,
    current,
    finished,
    stateOf: (nodeId) => {
      if (nodeId === current) return finished ? "stopped" : "current";
      if (entered.has(nodeId)) return "passed";
      return finished ? "not_reported" : "upcoming";
    },
  };
}

const SOURCE_LABELS: Record<ContextGraphNode["source"], string> = {
  // No MCP server is ever called yet (Epic 4), so say where the name comes from.
  mcp: "MCP server, named by the plan",
  local_docs: "Local docs",
  codebase_file: "Codebase file",
  claude_context: "Claude context",
};

/** Plain-text source label for one node, e.g. "Codebase file: `path/to/file.py`"
 * (spec Tasks) -- monospace reserved for the literal `source_ref` only, never
 * the label text itself (DESIGN.md UX-DR2). Falls back to the raw `source`
 * string if it's ever a value outside `SOURCE_LABELS` (e.g. a schema/backend
 * drift), rather than rendering `undefined`. */
function sourceLabel(node: ContextGraphNode): ReactNode {
  const label = SOURCE_LABELS[node.source] ?? node.source;
  if (!node.source_ref) return label;
  return (
    <>
      {label}: <code className="font-mono text-[12px]">{node.source_ref}</code>
    </>
  );
}

/**
 * Story 2.2: one card per context-graph node -- topic, source, and neighbor
 * topics as small tags. No graph-rendering library and no drawn lines (no UX
 * mock exists for this screen yet) -- neighbors render as plain topic tags,
 * resolved by node_id against this same agent's own `nodes` list.
 *
 * Story 2.3: a node whose `node_id` appears in `flightPath` also gets a
 * small numbered badge showing its 1-indexed position on that path -- still
 * no drawn route lines (Boundaries: extend this card UI, no React Flow).
 *
 * Story 3.4: with `progress`, each node also says where the agent is: the
 * node it works from now (announced politely), nodes passed, nodes not
 * reached or never reported, and nodes entered off the planned path. Only
 * what the agent reported is shown, never an estimate.
 */
export default function AgentContextGraph({
  nodes: nodesProp,
  flightPath: flightPathProp,
  progress,
}: AgentContextGraphProps) {
  const nodes = nodesProp ?? [];
  if (nodes.length === 0) {
    return <p className="text-small text-text2 dark:text-text2-dark">No context nodes for this agent.</p>;
  }

  const topicByNodeId = new Map(nodes.map((node) => [node.node_id, node.topic]));
  // 1-indexed position of each flight-path node_id, for the numbered badge --
  // built once here rather than an O(n) indexOf() per node below.
  const flightPath = flightPathProp ?? [];
  const flightPositionByNodeId = new Map(flightPath.map((nodeId, index) => [nodeId, index + 1]));
  const path = traversal(progress, new Set(topicByNodeId.keys()), flightPath);
  const topic = (nodeId: string) => topicByNodeId.get(nodeId) ?? nodeId;
  const running = path !== null && !path.finished;

  return (
    <div className="flex flex-col gap-space-2">
      {path && (
        <div data-testid="flight-progress" className="text-small text-text2 dark:text-text2-dark">
          {path.sequence.length === 0 ? (
            <p>
              {running
                ? "This agent hasn't reported a context node yet."
                : "This agent didn't report which context nodes it worked from, so only the plan is shown."}
            </p>
          ) : (
            <p className="break-words">
              Path taken: {path.sequence.map((nodeId) => topic(nodeId)).join(" → ")}
              {flightPath.length > 0 && path.sequence.some((nodeId, i) => flightPath[i] !== nodeId)
                ? ". Not the planned order."
                : ""}
            </p>
          )}
        </div>
      )}
      {/* Announced politely as it moves; only while the agent runs. */}
      <p className="sr-only" aria-live="polite" data-testid="flight-announcement">
        {running && path.current ? `Now working from ${topic(path.current)}` : ""}
      </p>
      {nodes.map((node) => {
        const flightPosition = flightPositionByNodeId.get(node.node_id);
        const state = path?.stateOf(node.node_id) ?? null;
        const offPath =
          flightPath.length > 0 && flightPosition === undefined && (path?.sequence.includes(node.node_id) ?? false);
        return (
          <div
            key={node.node_id}
            data-testid="context-node"
            data-node-id={node.node_id}
            data-state={state ?? "planned"}
            aria-current={state === "current" ? "step" : undefined}
            className={`relative rounded-sm border bg-surface px-space-3 py-space-2 dark:bg-surface-dark ${
              state ? STATE_STYLES[state].card : "border-black/10 dark:border-white/10"
            }`}
          >
            {flightPosition !== undefined && (
              <span
                aria-label={`Flight path position ${flightPosition}`}
                className="absolute right-space-2 top-space-2 flex h-5 w-5 items-center justify-center rounded-full bg-accent text-label font-bold text-white"
              >
                {flightPosition}
              </span>
            )}
            <p className="text-small font-bold text-text1 dark:text-text1-dark">{node.topic}</p>
            {(state || offPath) && (
              <div className="mt-space-1 flex flex-wrap items-center gap-space-1">
                {state && (
                  <span
                    data-testid="node-state"
                    className={`inline-flex items-center gap-space-1 rounded-full px-space-2 py-[2px] text-label font-semibold ${STATE_STYLES[state].tag}`}
                  >
                    {state === "current" && (
                      <span
                        aria-hidden="true"
                        className="h-2 w-2 rounded-full bg-status-executing motion-safe:animate-pulse dark:bg-status-executing-dark"
                      />
                    )}
                    {STATE_STYLES[state].label}
                  </span>
                )}
                {offPath && (
                  <span
                    data-testid="node-off-path"
                    className="rounded-full border border-dashed border-black/20 px-space-2 py-[1px] text-label text-text2 dark:border-white/20 dark:text-text2-dark"
                  >
                    Entered off the planned path
                  </span>
                )}
              </div>
            )}
            <p className="mt-space-1 text-label text-text2 dark:text-text2-dark">{sourceLabel(node)}</p>
            {node.neighbors.length > 0 && (
              <div className="mt-space-2 flex flex-wrap gap-space-1">
                {node.neighbors.map((neighborId) => (
                  <span
                    key={neighborId}
                    className="rounded-full bg-black/5 px-space-2 py-[2px] text-label text-text2 dark:bg-white/10 dark:text-text2-dark"
                  >
                    {topicByNodeId.get(neighborId) ?? neighborId}
                  </span>
                ))}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
