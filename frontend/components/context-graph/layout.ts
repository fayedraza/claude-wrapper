/** Where an agent's context nodes and lines go (Story 3.4b). Pure, so it can
 * be checked without a browser.
 *
 * The planned route runs left to right in its planned order, wrapping onto
 * new rows. A node off the route sits in a row under its first neighbour on
 * the route, or at the end if it has none. Every node takes a cell of one
 * grid, so no two ever overlap. */

import type { Point } from "@/components/canvas/layout";

export type { Point };

export const NODE_WIDTH = 192;
export const NODE_HEIGHT = 128;
const GAP_X = 64;
/** Between a route row and the off-route rows under it. */
const GAP_SUB = 36;
/** Above a route row: the lane a route line uses to wrap onto it. */
const GAP_ROW = 72;

export interface LayoutNode {
  node_id: string;
  neighbors: string[];
}

export interface ContextLayout {
  /** Top-left corner of each node. */
  positions: Map<string, Point>;
  /** The planned route: known node ids, in order, each once. */
  route: string[];
  /** Points each route line goes through, by `segmentId`. */
  segments: Map<string, Point[]>;
  /** Neighbour pairs, each once, minus those the route already joins. */
  links: [string, string][];
  width: number;
  height: number;
}

export function segmentId(from: string, to: string): string {
  return `${from}->${to}`;
}

const cellX = (column: number) => column * (NODE_WIDTH + GAP_X);

export function layoutContextGraph(nodes: LayoutNode[], flightPath: string[], columns = 4): ContextLayout {
  const cols = Math.max(1, Math.floor(columns));
  const known = new Map(nodes.map((node) => [node.node_id, node]));
  const route = [...new Set(flightPath.filter((id) => known.has(id)))];
  const onRoute = new Map(route.map((id, index) => [id, index] as const));

  // Neighbours both ways: the plan may list a link on one side only.
  const neighbours = new Map<string, string[]>(nodes.map((node) => [node.node_id, []]));
  for (const node of nodes) {
    for (const other of node.neighbors) {
      if (other === node.node_id || !known.has(other)) continue;
      neighbours.get(node.node_id)!.push(other);
    }
  }
  for (const node of nodes) {
    for (const other of node.neighbors) {
      if (other === node.node_id || !known.has(other)) continue;
      const back = neighbours.get(other)!;
      if (!back.includes(node.node_id)) back.push(node.node_id);
    }
  }

  // Each off-route node's anchor: its first neighbour on the route.
  const anchored = new Map<number, { id: string; column: number }[]>();
  const loose: string[] = [];
  for (const node of nodes) {
    if (onRoute.has(node.node_id)) continue;
    const anchor = neighbours.get(node.node_id)!.find((other) => onRoute.has(other));
    if (anchor === undefined) {
      loose.push(node.node_id);
      continue;
    }
    const index = onRoute.get(anchor)!;
    const row = Math.floor(index / cols);
    (anchored.get(row) ?? anchored.set(row, []).get(row)!).push({ id: node.node_id, column: index % cols });
  }

  const positions = new Map<string, Point>();
  const routeRows = Math.ceil(route.length / cols);
  let y = 0;
  let started = false;
  const nextRow = (gap: number) => {
    if (started) y += NODE_HEIGHT + gap;
    started = true;
  };

  for (let row = 0; row < routeRows; row++) {
    nextRow(GAP_ROW);
    route.slice(row * cols, (row + 1) * cols).forEach((id, column) => positions.set(id, { x: cellX(column), y }));
    // Under the route row: as near its anchor's column as the row allows.
    const under = [...(anchored.get(row) ?? [])].sort((a, b) => a.column - b.column);
    let free = cols;
    for (const { id, column } of under) {
      let at = Math.max(column, free);
      if (at >= cols) {
        nextRow(GAP_SUB);
        at = column;
      }
      positions.set(id, { x: cellX(at), y });
      free = at + 1;
    }
  }
  // Nothing on the route to sit by: rows at the end.
  loose.forEach((id, index) => {
    if (index % cols === 0) nextRow(GAP_ROW);
    positions.set(id, { x: cellX(index % cols), y });
  });

  const segments = new Map<string, Point[]>();
  // A wrapping line goes out past the right-hand column, then along the lane
  // above the next route row, so it never crosses a node.
  const margin = cellX(cols) - GAP_X / 2;
  for (let i = 0; i + 1 < route.length; i++) {
    const a = positions.get(route[i])!;
    const b = positions.get(route[i + 1])!;
    const out = { x: a.x + NODE_WIDTH, y: a.y + NODE_HEIGHT / 2 };
    const points =
      a.y === b.y
        ? [out, { x: b.x, y: b.y + NODE_HEIGHT / 2 }]
        : [
            out,
            { x: margin, y: out.y },
            { x: margin, y: b.y - GAP_ROW / 2 },
            { x: b.x + NODE_WIDTH / 2, y: b.y - GAP_ROW / 2 },
            { x: b.x + NODE_WIDTH / 2, y: b.y },
          ];
    segments.set(segmentId(route[i], route[i + 1]), points);
  }

  const joined = new Set<string>();
  for (let i = 0; i + 1 < route.length; i++) joined.add([route[i], route[i + 1]].sort().join("\n"));
  const links: [string, string][] = [];
  const seen = new Set<string>();
  for (const [id, others] of neighbours) {
    for (const other of others) {
      const key = [id, other].sort().join("\n");
      if (seen.has(key)) continue;
      seen.add(key);
      if (!joined.has(key)) links.push([id, other]);
    }
  }

  let width = 0;
  for (const { x } of positions.values()) width = Math.max(width, x + NODE_WIDTH);
  return { positions, route, segments, links, width, height: started ? y + NODE_HEIGHT : 0 };
}

export function centerOf(layout: ContextLayout, id: string): Point | null {
  const at = layout.positions.get(id);
  return at ? { x: at.x + NODE_WIDTH / 2, y: at.y + NODE_HEIGHT / 2 } : null;
}

/** Where the plane sits on a node: the middle of its top edge. */
export function restOf(layout: ContextLayout, id: string): Point | null {
  const at = layout.positions.get(id);
  return at ? { x: at.x + NODE_WIDTH / 2, y: at.y } : null;
}

/** The plane's way from one node to the next: along the route line when the
 * move follows the plan, straight across otherwise. */
export function flightPoints(layout: ContextLayout, from: string, to: string): Point[] | null {
  const start = restOf(layout, from);
  const end = restOf(layout, to);
  if (!start || !end) return null;
  const along = layout.segments.get(segmentId(from, to));
  return along ? [start, ...along, end] : [start, end];
}
