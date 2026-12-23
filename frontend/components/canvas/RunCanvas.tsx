"use client";

import "@xyflow/react/dist/style.css";

import {
  Background,
  BaseEdge,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeChange,
  type NodeProps,
  type ReactFlowInstance,
} from "@xyflow/react";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";

import TaskTypeLabel from "@/components/run/TaskTypeLabel";
import StatusChip, { STATUS_STYLES, type RowStatus } from "@/components/run/StatusChip";
import { cancelledOf, estimated, NONE_YET, REUSED } from "@/components/run/telemetry";
import { formatTokenCount } from "@/lib/format";
import type { RunAgentView } from "@/lib/runs-api";
import { mcpLine } from "@/lib/tool-activity";
import { ServerNames } from "@/components/run/RunServers";
import { CARD_HEIGHT, CARD_WIDTH, edgeId, layoutAgents, routePath, type Point } from "./layout";

type AgentNode = Node<{ agent: RunAgentView; revoked: ReadonlySet<string> }, "agent">;
type RouteEdge = Edge<{ points: Point[] }, "route">;

/** Actual against expected tokens for a card, worded as in the list; the
 * details have the rest. */
function tokenSummary(agent: RunAgentView): string | null {
  if (agent.kept_from) return REUSED;
  const hasActual = agent.input_tokens != null || agent.output_tokens != null;
  if (!hasActual && agent.estimated_tokens == null) return null;
  const used = (agent.input_tokens ?? 0) + (agent.output_tokens ?? 0);
  const actual = hasActual ? `${agent.tokens_estimated ? "at least " : ""}${formatTokenCount(used)}` : NONE_YET;
  return `Tokens ${actual} · ${estimated(agent.estimated_tokens == null ? null : formatTokenCount(agent.estimated_tokens))}`;
}

/** Tokens spent on work that was stopped, kept apart from the rest. */
function cancelledSummary(agent: RunAgentView): string | null {
  const cancelled = cancelledOf(agent);
  return cancelled > 0 ? `at least ${formatTokenCount(cancelled)} cancelled` : null;
}

// This canvas's React Flow id, and so the id of the keyboard help it gives
// every card (`react-flow__node-desc-<id>`), kept when a card adds its own
// description.
const FLOW_ID = "run-canvas";
const NODE_HELP_ID = `react-flow__node-desc-${FLOW_ID}`;

/** The id of an agent card's MCP line. */
function mcpLineId(agentId: string): string {
  return `card-mcp-${agentId}`;
}

function AgentCard({ data: { agent, revoked }, selected }: NodeProps<AgentNode>) {
  const status: RowStatus = agent.status ?? "planned";
  const tokens = tokenSummary(agent);
  const cancelled = cancelledSummary(agent);
  const mcp = mcpLine(agent, revoked);
  const above = tokens || cancelled || mcp;
  return (
    <div
      data-testid={`card-${agent.agent_id}`}
      data-status={status}
      style={{ width: CARD_WIDTH, height: CARD_HEIGHT }}
      className={`flex flex-col overflow-hidden rounded-[18px] border bg-surface px-space-4 py-space-3 text-left dark:bg-surface-dark ${
        agent.status === null
          ? "border-dashed border-[#D9D2C0] dark:border-white/25"
          : "border-[#EFE7DA] shadow-[0_2px_8px_rgba(0,0,0,.05)] dark:border-white/10"
      } ${selected ? "ring-2 ring-accent" : ""}`}
    >
      <Handle type="target" position={Position.Top} isConnectable={false} className="!opacity-0" />
      <span aria-hidden className={`mb-[6px] h-[4px] w-[34px] flex-shrink-0 rounded-full ${STATUS_STYLES[status].rail}`} />
      <span className="truncate text-small font-bold text-text1 dark:text-text1-dark" title={agent.agent_id}>
        {agent.agent_id}
      </span>
      <span className="truncate text-label text-text2 dark:text-text2-dark" title={agent.responsibility}>
        {agent.task_type && (
          <>
            <TaskTypeLabel type={agent.task_type} />
            {" · "}
          </>
        )}
        {agent.responsibility}
      </span>
      {tokens && (
        <span className="mt-auto truncate text-label text-text2 dark:text-text2-dark" title={tokens}>
          {tokens}
        </span>
      )}
      {cancelled && (
        <span className={`${tokens ? "" : "mt-auto"} truncate text-label text-text2 dark:text-text2-dark`} title={cancelled}>
          {cancelled}
        </span>
      )}
      {mcp && (
        <>
          <span
            data-testid="card-mcp"
            className={`${tokens || cancelled ? "" : "mt-auto"} truncate text-label text-text2 dark:text-text2-dark`}
            title={mcp.text}
          >
            {/* Story 4.2: a revoked server crossed out, and saying so. */}
            MCP: <ServerNames servers={mcp.list} />
            {mcp.calling}
          </span>
          {/* The card's description: its servers only, which don't change
              as calls start and end. */}
          <span id={mcpLineId(agent.agent_id)} hidden>
            {mcp.servers}
          </span>
        </>
      )}
      <span className={`${above ? "mt-[4px]" : "mt-auto"} flex min-w-0 items-center justify-between gap-space-2`}>
        <StatusChip status={status} />
        {agent.status === "waiting_input" && (
          <span className="text-label font-bold text-text1 dark:text-text1-dark">
            {/* Story 4.3a: waiting on a found server's key, not a question. */}
            {agent.setup && !agent.question ? "⚠ Setup" : "? Question"}
          </span>
        )}
      </span>
      <Handle type="source" position={Position.Bottom} isConnectable={false} className="!opacity-0" />
    </div>
  );
}

function RouteArrow({ sourceX, sourceY, targetX, targetY, data, style, markerEnd }: EdgeProps<RouteEdge>) {
  const path = routePath([{ x: sourceX, y: sourceY }, ...(data?.points ?? []), { x: targetX, y: targetY }]);
  return <BaseEdge path={path} style={style} markerEnd={markerEnd} />;
}

const NODE_TYPES = { agent: AgentCard };
const EDGE_TYPES = { route: RouteArrow };
const FIT = { padding: 0.1, maxZoom: 1 };

// React Flow's own text tells people to move and delete cards, which this
// canvas doesn't allow.
const ARIA_LABELS = {
  "node.a11yDescription.default": "Press Enter or Space to show this agent's details, and Escape to clear them.",
  "node.a11yDescription.keyboardDisabled": "Press Enter or Space to show this agent's details, and Escape to clear them.",
};

const COARSE_POINTER = "(pointer: coarse)";
function useTouchScreen(): boolean {
  return useSyncExternalStore(
    (changed) => {
      const query = window.matchMedia(COARSE_POINTER);
      query.addEventListener("change", changed);
      return () => query.removeEventListener("change", changed);
    },
    () => window.matchMedia(COARSE_POINTER).matches,
    () => false
  );
}

const LEGEND: RowStatus[] = ["planned", "executing", "completed", "failed", "cancelled", "waiting_input", "trouble"];

const NO_REVOKED: ReadonlySet<string> = new Set();

interface RunCanvasProps {
  agents: RunAgentView[];
  /** Story 4.2: the servers revoked during the run. */
  revoked?: ReadonlySet<string>;
  selectedId: string | null;
  onSelect: (agentId: string | null) => void;
}

/**
 * The run as a map (Story 3.3, `key-dag-canvas.html`): one card per agent,
 * with arrows for `depends_on` only, i.e. which agent must finish before
 * which. Not a flight path: context never appears here as lines.
 */
export default function RunCanvas({ agents, revoked = NO_REVOKED, selectedId, onSelect }: RunCanvasProps) {
  // Positions depend only on how agents are linked, so a status change never
  // moves a card.
  const shape = JSON.stringify(agents.map((a) => [a.agent_id, a.depends_on]));
  // Fewer cards per row in a narrow window, so they stay readable.
  const [columns, setColumns] = useState(5);
  const layout = useMemo(
    () =>
      layoutAgents(
        (JSON.parse(shape) as [string, string[]][]).map(([agent_id, depends_on]) => ({ agent_id, depends_on })),
        columns
      ),
    [shape, columns]
  );

  const nodes = useMemo<AgentNode[]>(
    () =>
      agents.map((agent) => ({
        id: agent.agent_id,
        type: "agent",
        position: layout.cards.get(agent.agent_id) ?? { x: 0, y: 0 },
        data: { agent, revoked },
        width: CARD_WIDTH,
        height: CARD_HEIGHT,
        selected: agent.agent_id === selectedId,
        ariaRole: "button",
        ariaLabel: [
          agent.agent_id,
          agent.task_type,
          agent.status === null ? "planned" : STATUS_STYLES[agent.status].label,
          agent.depends_on.length > 0 ? `after ${agent.depends_on.join(", ")}` : null,
        ]
          .filter(Boolean)
          .join(", "),
        domAttributes: {
          "aria-pressed": agent.agent_id === selectedId,
          "aria-roledescription": "agent",
          // Its MCP line, read as a description after React Flow's own
          // keyboard help: not announced as it changes.
          ...(mcpLine(agent, revoked) ? { "aria-describedby": `${NODE_HELP_ID} ${mcpLineId(agent.agent_id)}` } : {}),
        },
      })),
    [agents, layout, selectedId, revoked]
  );

  const edges = useMemo<RouteEdge[]>(
    () =>
      agents.flatMap((agent) =>
        agent.depends_on.flatMap((dep) => {
          const id = edgeId(dep, agent.agent_id);
          const points = layout.routes.get(id);
          if (!points) return [];
          const active = agent.status === "executing";
          const color = active ? "var(--canvas-active)" : "var(--canvas-line)";
          return {
            id,
            type: "route",
            source: dep,
            target: agent.agent_id,
            data: { points },
            animated: active,
            focusable: false,
            selectable: false,
            style: { stroke: color, strokeWidth: active ? 2.5 : 1.5 },
            markerEnd: { type: MarkerType.ArrowClosed, color, width: 18, height: 18 },
          } satisfies RouteEdge;
        })
      ),
    [agents, layout]
  );

  // Clicks, Enter, Space and Escape all arrive here as selection changes.
  const onNodesChange = useCallback(
    (changes: NodeChange<AgentNode>[]) => {
      const selections = changes.filter((change) => change.type === "select");
      const chosen = selections.find((change) => change.selected);
      if (chosen) onSelect(chosen.id);
      else if (selections.length > 0) onSelect(null);
    },
    [onSelect]
  );

  const containerRef = useRef<HTMLDivElement>(null);
  const flowRef = useRef<ReactFlowInstance<AgentNode, RouteEdge> | null>(null);
  // Once the user has moved or zoomed the view, it is theirs.
  const movedRef = useRef(false);
  const touch = useTouchScreen();

  const onInit = useCallback((flow: ReactFlowInstance<AgentNode, RouteEdge>) => {
    flowRef.current = flow;
  }, []);

  // Keep everything in view when the window changes, never on a status change.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    let width = 0;
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.round(entry.contentRect.width);
      if (next === width) return;
      width = next;
      setColumns(next < 640 ? 2 : next < 900 ? 4 : 5);
      if (!movedRef.current) void flowRef.current?.fitView(FIT);
    });
    observer.observe(container);
    return () => observer.disconnect();
  }, []);
  // Other cards per row means everything moved, so the old view is useless.
  useEffect(() => {
    movedRef.current = false;
    void flowRef.current?.fitView(FIT);
  }, [layout]);

  const shown = LEGEND.filter((status) => agents.some((agent) => (agent.status ?? "planned") === status));

  return (
    <div className="mt-space-3">
      <ul aria-label="Statuses in this run" className="mb-space-2 flex flex-wrap gap-x-space-4 gap-y-space-1">
        {shown.map((status) => (
          <li key={status} className="flex items-center gap-[6px] text-label text-text2 dark:text-text2-dark">
            <span aria-hidden className={`h-[8px] w-[8px] rounded-full ${STATUS_STYLES[status].dot}`} />
            {STATUS_STYLES[status].label}
          </li>
        ))}
      </ul>
      <div
        ref={containerRef}
        role="group"
        aria-label="Canvas: agents and the order they run in"
        // As tall as the map needs, within the window.
        style={{ height: `clamp(260px, ${Math.round(layout.height * 1.25)}px, min(900px, 80vh))` }}
        className="run-canvas overflow-hidden rounded-lg border border-[#EFE7DA] bg-bg dark:border-white/10 dark:bg-bg-dark"
      >
        <ReactFlow
          id={FLOW_ID}
          nodes={nodes}
          edges={edges}
          nodeTypes={NODE_TYPES}
          edgeTypes={EDGE_TYPES}
          ariaLabelConfig={ARIA_LABELS}
          onNodesChange={onNodesChange}
          onInit={onInit}
          fitView
          fitViewOptions={FIT}
          minZoom={0.05}
          maxZoom={1.75}
          nodesDraggable={false}
          nodesConnectable={false}
          edgesFocusable={false}
          deleteKeyCode={null}
          multiSelectionKeyCode={null}
          selectionKeyCode={null}
          // Space scrolls the page, as everywhere else.
          panActivationKeyCode={null}
          // Scrolling, or swiping with one finger, moves the page past the
          // canvas. Pinching, two fingers and the buttons zoom or move it.
          zoomOnScroll={false}
          preventScrolling={false}
          panOnDrag={!touch}
          onMoveStart={(event) => {
            if (event) movedRef.current = true;
          }}
        >
          <Background gap={22} color="var(--canvas-dots)" />
          <Controls
            showInteractive={false}
            fitViewOptions={FIT}
            onFitView={() => {
              movedRef.current = false;
            }}
          />
        </ReactFlow>
      </div>
    </div>
  );
}
