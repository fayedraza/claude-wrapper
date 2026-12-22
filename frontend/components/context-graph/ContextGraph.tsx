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
  ViewportPortal,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeProps,
  type ReactFlowInstance,
} from "@xyflow/react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";

import { routePath } from "@/components/canvas/layout";
import type { ContextGraphNode } from "@/lib/meta-planner-api";
import {
  centerOf,
  flightPoints,
  layoutContextGraph,
  NODE_HEIGHT,
  NODE_WIDTH,
  segmentId,
  type ContextLayout,
} from "./layout";
import type { ContextGraphProps, NodeState } from "./types";

/** How long the plane takes to reach the next node: well under a second. */
export const FLIGHT_MS = 700;

const SOURCE_WORDS: Record<ContextGraphNode["source"], string> = {
  mcp: "MCP server",
  claude_context: "Claude context",
  codebase_file: "Codebase file",
  local_docs: "Local docs",
};

/** Story 4.1a: a node with `mcp_server` uses one of the developer's own
 * servers; older plans' MCP nodes keep the plain label. */
function sourceWords(node: ContextGraphNode): string {
  if (node.source === "mcp" && node.mcp_server) return "Your MCP server";
  return SOURCE_WORDS[node.source] ?? node.source;
}

interface DrawnNodeData extends Record<string, unknown> {
  node: ContextGraphNode;
  step: number | null;
  state: NodeState | null;
  stateLabel: string | null;
  offPlan: boolean;
  outOfOrder: boolean;
  /** Whether the plane rests here, and why. */
  plane: "here" | "landed" | null;
}

type DrawnNode = Node<DrawnNodeData, "context">;
type PathEdgeType = Edge<{ d: string }, "link" | "route" | "detour">;

const BORDERS: Record<NodeState | "planned", string> = {
  planned: "border-[#EFE7DA] dark:border-white/10",
  current: "border-status-executing ring-2 ring-status-executing/40 dark:border-status-executing-dark dark:ring-status-executing-dark/40",
  stopped: "border-status-cancelled dark:border-status-cancelled-dark",
  passed: "border-[#EFE7DA] dark:border-white/10",
  upcoming: "border-dashed border-[#C4C3CE] dark:border-white/25",
  not_reported: "border-dashed border-[#C4C3CE] dark:border-white/25",
};

const LANDED = "Landed here";
const OFF_PATH = "Entered off the planned path";
const OUT_OF_ORDER = "Entered out of the planned order";

/** A small plane, nose to the right. Decoration only: the node says where
 * the agent is in words. */
export function PlaneIcon({ className = "" }: { className?: string }) {
  return (
    <svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" width="22" height="22" className={className}>
      <path
        d="M22 12c0-.8-.7-1.4-1.5-1.4h-5.2L10.6 3H8.4l2.4 7.6H5.6L3.8 8H2l1.2 4L2 16h1.8l1.8-2.6h5.2L8.4 21h2.2l4.7-7.6h5.2c.8 0 1.5-.6 1.5-1.4Z"
        fill="currentColor"
      />
    </svg>
  );
}

function ContextNodeCard({ data }: NodeProps<DrawnNode>) {
  const { node, step, state, stateLabel, offPlan, outOfOrder, plane } = data;
  return (
    <div
      data-testid="drawn-node"
      data-drawn-id={node.node_id}
      data-state={state ?? "planned"}
      style={{ width: NODE_WIDTH, height: NODE_HEIGHT }}
      className={`relative flex flex-col rounded-[14px] border bg-surface px-[12px] pb-[10px] pt-[9px] text-left shadow-[0_2px_8px_rgba(0,0,0,.05)] dark:bg-surface-dark ${
        BORDERS[state ?? "planned"]
      }`}
    >
      <Handle type="target" position={Position.Left} isConnectable={false} className="!opacity-0" />
      {step !== null && (
        <span className="absolute -left-[9px] -top-[9px] flex h-5 w-5 items-center justify-center rounded-full border-2 border-bg bg-text1 text-[10px] font-bold text-white dark:border-bg-dark dark:bg-text1-dark dark:text-text1">
          <span className="sr-only">Route stop </span>
          {step}
        </span>
      )}
      {plane && (
        <span
          data-testid="context-plane"
          data-plane={plane}
          className="absolute -top-[12px] left-1/2 -translate-x-1/2 rounded-full bg-surface text-status-executing dark:bg-surface-dark dark:text-status-executing-dark"
        >
          <PlaneIcon />
        </span>
      )}
      <span className="truncate text-[9px] font-bold uppercase tracking-[0.04em] text-text2 dark:text-text2-dark" title={node.source_ref ?? undefined}>
        {sourceWords(node)}
      </span>
      <span className="line-clamp-2 text-[12.5px] font-semibold leading-[1.3] text-text1 dark:text-text1-dark" title={node.topic}>
        {node.topic}
      </span>
      <span className="mt-auto flex flex-col gap-[2px] text-[11px] font-semibold leading-tight text-text2 dark:text-text2-dark">
        {(stateLabel || plane === "landed") && (
          <span className="flex flex-wrap items-center gap-x-[6px]">
            {state === "current" && (
              <span
                aria-hidden="true"
                className="h-2 w-2 rounded-full bg-status-executing motion-safe:animate-pulse dark:bg-status-executing-dark"
              />
            )}
            {stateLabel && <span data-testid="drawn-node-state">{stateLabel}</span>}
            {plane === "landed" && <span>· {LANDED}</span>}
          </span>
        )}
        {offPlan && <span data-testid="drawn-node-off-plan">{OFF_PATH}</span>}
        {outOfOrder && <span data-testid="drawn-node-out-of-order">{OUT_OF_ORDER}</span>}
      </span>
      <Handle type="source" position={Position.Right} isConnectable={false} className="!opacity-0" />
    </div>
  );
}

function PathEdge({ data, style, markerEnd }: EdgeProps<PathEdgeType>) {
  return <BaseEdge path={data?.d ?? ""} style={style} markerEnd={markerEnd} interactionWidth={0} />;
}

const NODE_TYPES = { context: ContextNodeCard };
const HANDLES: NonNullable<DrawnNode["handles"]> = [
  { type: "target", position: Position.Left, x: 0, y: NODE_HEIGHT / 2, width: 1, height: 1 },
  { type: "source", position: Position.Right, x: NODE_WIDTH, y: NODE_HEIGHT / 2, width: 1, height: 1 },
];
const EDGE_TYPES = { link: PathEdge, route: PathEdge, detour: PathEdge };
const FIT = { padding: 0.12, maxZoom: 1 };

const columnsFor = (width: number) => Math.max(2, Math.min(5, Math.round(width / 240)));

function useMediaQuery(query: string): boolean {
  return useSyncExternalStore(
    (changed) => {
      const list = window.matchMedia(query);
      list.addEventListener("change", changed);
      return () => list.removeEventListener("change", changed);
    },
    () => window.matchMedia(query).matches,
    () => false
  );
}

function straight(layout: ContextLayout, from: string, to: string): string {
  const a = centerOf(layout, from);
  const b = centerOf(layout, to);
  return a && b ? `M ${a.x} ${a.y} L ${b.x} ${b.y}` : "";
}

interface Flight {
  from: string;
  to: string;
  id: number;
}

/**
 * One agent's context graph, drawn (Story 3.4b, styled after
 * `key-flight-path-full.html`): its nodes, plain lines between neighbours,
 * and the planned route numbered on top. Live, the route behind the agent is
 * solid and the rest dashed, and a plane sits on the node it works from,
 * flying along the route as it reports the next one. Not editable: nothing
 * can be dragged, connected or selected. The card list beside it is the
 * keyboard and screen-reader alternative.
 */
export default function ContextGraph({ agentId, nodes, flightPath, progress, tall = false }: ContextGraphProps) {
  // Positions depend only on the graph's shape and the room it has, so
  // progress never moves a node.
  const shape = JSON.stringify([nodes.map((n) => [n.node_id, n.neighbors]), flightPath]);
  // Unknown until the space is measured, just before the first draw, so the
  // first layout is the final one.
  const [columns, setColumns] = useState<number | null>(null);
  const layout = useMemo(() => {
    const [shapeNodes, path] = JSON.parse(shape) as [[string, string[]][], string[]];
    return layoutContextGraph(
      shapeNodes.map(([node_id, neighbors]) => ({ node_id, neighbors })),
      path,
      columns ?? 3
    );
  }, [shape, columns]);

  const reducedMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const touch = useMediaQuery("(pointer: coarse)");

  // Only the latest move flies: a new report replaces a flight under way.
  const planeAt = progress?.planeAt ?? null;
  const [shownAt, setShownAt] = useState(planeAt);
  const [flight, setFlight] = useState<Flight | null>(null);
  if (shownAt !== planeAt) {
    setShownAt(planeAt);
    setFlight(
      !reducedMotion && shownAt && planeAt ? { from: shownAt, to: planeAt, id: (flight?.id ?? 0) + 1 } : null
    );
  }
  // In case the animation never reports its end (a hidden tab).
  useEffect(() => {
    if (!flight) return;
    const timer = window.setTimeout(() => setFlight(null), FLIGHT_MS + 250);
    return () => window.clearTimeout(timer);
  }, [flight]);
  const flying = flight && !reducedMotion ? flight : null;
  const flightD = useMemo(() => {
    if (!flying) return null;
    const points = flightPoints(layout, flying.from, flying.to);
    return points ? routePath(points) : null;
  }, [flying, layout]);

  const steps = useMemo(() => new Map(layout.route.map((id, index) => [id, index + 1])), [layout]);

  const drawnNodes = useMemo<DrawnNode[]>(
    () =>
      nodes.flatMap((node) => {
        const position = layout.positions.get(node.node_id);
        if (!position) return [];
        const entry = progress?.states.get(node.node_id) ?? null;
        const step = steps.get(node.node_id) ?? null;
        const offPlan = progress?.offPlan.has(node.node_id) ?? false;
        const outOfOrder = progress?.outOfOrder.has(node.node_id) ?? false;
        const planeHere = progress !== null && planeAt === node.node_id && !(flightD && flying?.to === node.node_id);
        const plane = planeHere ? (progress.landed ? "landed" : "here") : null;
        return {
          id: node.node_id,
          type: "context",
          position,
          width: NODE_WIDTH,
          height: NODE_HEIGHT,
          // Known up front, so a line never waits on the node being measured.
          handles: HANDLES,
          data: { node, step, state: entry?.state ?? null, stateLabel: entry?.label ?? null, offPlan, outOfOrder, plane },
          draggable: false,
          selectable: false,
          connectable: false,
          focusable: false,
          ariaLabel: [
            step !== null ? `Route stop ${step}` : null,
            node.topic,
            sourceWords(node),
            // Words for what the plane shows: current and stopped are the
            // state itself.
            entry?.label,
            plane === "landed" ? LANDED : null,
            offPlan ? OFF_PATH : null,
            outOfOrder ? OUT_OF_ORDER : null,
          ]
            .filter(Boolean)
            .join(", "),
          domAttributes: { "aria-roledescription": "context node" },
        } satisfies DrawnNode;
      }),
    [nodes, layout, progress, steps, planeAt, flightD, flying]
  );

  const edges = useMemo<PathEdgeType[]>(() => {
    const base = { focusable: false, selectable: false, deletable: false } as const;
    const moves = new Set<string>();
    const sequence = progress?.sequence ?? [];
    for (let i = 1; i < sequence.length; i++) {
      if (sequence[i - 1] !== sequence[i]) moves.add(segmentId(sequence[i - 1], sequence[i]));
    }
    const links: PathEdgeType[] = layout.links.map(([a, b]) => ({
      ...base,
      id: `link:${a}|${b}`,
      type: "link",
      source: a,
      target: b,
      data: { d: straight(layout, a, b) },
      style: { stroke: "var(--cg-link)", strokeWidth: 1.5 },
    }));
    const route: PathEdgeType[] = [...layout.segments].map(([id, points]) => {
      const [from, to] = id.split("->");
      const passed = moves.has(id);
      const planned = progress === null;
      const color = passed || planned ? "var(--cg-route)" : "var(--cg-upcoming)";
      return {
        ...base,
        id: `route:${id}`,
        type: "route",
        source: from,
        target: to,
        className: passed ? "is-passed" : planned ? "is-planned" : "is-upcoming",
        data: { d: routePath(points) },
        style: {
          stroke: color,
          strokeWidth: passed ? 3 : 2.5,
          strokeDasharray: passed || planned ? undefined : "6 6",
        },
        markerEnd: { type: MarkerType.ArrowClosed, color, width: 16, height: 16 },
      };
    });
    // Moves off the plan, or out of its order: a dashed detour.
    const detours: PathEdgeType[] = [...moves]
      .filter((id) => !layout.segments.has(id))
      .map((id): PathEdgeType => {
        const [from, to] = id.split("->");
        return {
          ...base,
          id: `detour:${id}`,
          type: "detour",
          source: from,
          target: to,
          data: { d: straight(layout, from, to) },
          style: { stroke: "var(--cg-route)", strokeWidth: 2.5, strokeDasharray: "4 5" },
          markerEnd: { type: MarkerType.ArrowClosed, color: "var(--cg-route)", width: 16, height: 16 },
        };
      })
      .filter((edge) => edge.data?.d !== "");
    return [...links, ...route, ...detours];
  }, [layout, progress]);

  const containerRef = useRef<HTMLDivElement>(null);
  const flowRef = useRef<ReactFlowInstance<DrawnNode, PathEdgeType> | null>(null);
  // Once the user has moved or zoomed the view, it is theirs.
  const movedRef = useRef(false);
  const onInit = useCallback((flow: ReactFlowInstance<DrawnNode, PathEdgeType>) => {
    flowRef.current = flow;
  }, []);

  // Fewer nodes per row in a narrow space. Measured before the first paint;
  // after that, a new size refits the view unless the user has moved it.
  useLayoutEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    let width = Math.round(container.getBoundingClientRect().width);
    setColumns(columnsFor(width));
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.round(entry.contentRect.width);
      if (next === width) return;
      width = next;
      setColumns(columnsFor(next));
      if (!movedRef.current) void flowRef.current?.fitView(FIT);
    });
    observer.observe(container);
    return () => observer.disconnect();
  }, []);
  // Another set of nodes starts afresh; otherwise a moved view stays put.
  // Fitted on the next frame, once React Flow has the new positions.
  const shapeRef = useRef(shape);
  useEffect(() => {
    if (shapeRef.current !== shape) {
      shapeRef.current = shape;
      movedRef.current = false;
    }
    if (movedRef.current) return;
    const frame = requestAnimationFrame(() => void flowRef.current?.fitView(FIT));
    return () => cancelAnimationFrame(frame);
  }, [layout, shape]);

  const height = Math.round(layout.height * 0.85) + 72;
  return (
    <div
      ref={containerRef}
      role="group"
      aria-label={`Context graph of ${agentId}, drawn. The same nodes are listed below.`}
      data-testid="context-graph"
      style={{ height: tall ? `clamp(320px, ${height}px, 70vh)` : `clamp(220px, ${height}px, 460px)` }}
      className={`context-graph ${tall ? "" : "context-graph--inline"} overflow-hidden rounded-lg border border-[#EFE7DA] bg-bg dark:border-white/10 dark:bg-bg-dark`}
    >
      {columns !== null && (
      <ReactFlow
        nodes={drawnNodes}
        edges={edges}
        nodeTypes={NODE_TYPES}
        edgeTypes={EDGE_TYPES}
        onInit={onInit}
        fitView
        fitViewOptions={FIT}
        minZoom={0.1}
        maxZoom={1.75}
        nodesDraggable={false}
        nodesConnectable={false}
        nodesFocusable={false}
        edgesFocusable={false}
        elementsSelectable={false}
        deleteKeyCode={null}
        multiSelectionKeyCode={null}
        selectionKeyCode={null}
        panActivationKeyCode={null}
        zoomOnScroll={false}
        zoomOnDoubleClick={false}
        preventScrolling={false}
        // Inline, one finger scrolls the page past the graph; in the panel the
        // graph is the whole content, so one finger moves it.
        panOnDrag={!touch || tall}
        onMoveStart={(event) => {
          if (event) movedRef.current = true;
        }}
      >
        <Background gap={22} color="var(--cg-dots)" />
        <Controls
          showInteractive={false}
          fitViewOptions={FIT}
          onFitView={() => {
            movedRef.current = false;
          }}
        />
        {flying && flightD && (
          <ViewportPortal>
            <div
              key={flying.id}
              data-testid="context-plane-flight"
              aria-hidden="true"
              className="context-plane-flight text-status-executing dark:text-status-executing-dark"
              style={{ offsetPath: `path("${flightD}")`, animationDuration: `${FLIGHT_MS}ms` }}
              onAnimationEnd={() => setFlight((current) => (current?.id === flying.id ? null : current))}
            >
              <PlaneIcon />
            </div>
          </ViewportPortal>
        )}
      </ReactFlow>
      )}
    </div>
  );
}
