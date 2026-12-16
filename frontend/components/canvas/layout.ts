/** Where cards and arrows go. Pure, so it can be checked without a browser. */

export const CARD_WIDTH = 230;
export const CARD_HEIGHT = 112;
const GAP_X = 36;
const GAP_Y = 72;
/** Space kept in a row for an arrow passing through it. */
const LANE_WIDTH = 12;

export interface LayoutAgent {
  agent_id: string;
  depends_on: string[];
}

export interface Point {
  x: number;
  y: number;
}

export interface Layout {
  /** Top-left corner of each agent's card. */
  cards: Map<string, Point>;
  /** Points each arrow goes through between its two cards, by `edgeId`.
   * Empty unless it skips a row. */
  routes: Map<string, Point[]>;
  width: number;
  height: number;
}

export function edgeId(from: string, to: string): string {
  return `${from}->${to}`;
}

/** Each agent's dependency level: one more than the deepest it depends on. */
function findLevels(agents: LayoutAgent[]): Map<string, number> {
  const byId = new Map(agents.map((agent) => [agent.agent_id, agent]));
  const levels = new Map<string, number>();
  // The planner refuses loops; `path` only keeps a damaged run from hanging.
  function visit(id: string, path: Set<string>): number {
    const known = levels.get(id);
    if (known !== undefined) return known;
    if (path.has(id)) return 0;
    path.add(id);
    let level = 0;
    for (const dep of byId.get(id)?.depends_on ?? []) {
      if (dep !== id && byId.has(dep)) level = Math.max(level, visit(dep, path) + 1);
    }
    path.delete(id);
    levels.set(id, level);
    return level;
  }
  for (const agent of agents) visit(agent.agent_id, new Set());
  return levels;
}

/**
 * Rows of at most `columns` cards, each card below everything it depends on.
 *
 * An arrow that skips rows gets a lane of its own in every row it passes, so
 * it never runs behind a card, where it would look like a different link.
 * Within a row, cards and lanes sit near the middle of what leads to them,
 * which keeps arrows short and mostly uncrossed.
 */
export function layoutAgents(agents: LayoutAgent[], columns = 5): Layout {
  const levels = findLevels(agents);
  const byLevel: LayoutAgent[][] = [];
  for (const agent of agents) (byLevel[levels.get(agent.agent_id)!] ??= []).push(agent);
  const rows = byLevel.flatMap((level) =>
    Array.from({ length: Math.ceil(level.length / columns) }, (_, i) => level.slice(i * columns, (i + 1) * columns))
  );
  const rowOf = new Map(rows.flatMap((row, index) => row.map((agent) => [agent.agent_id, index] as const)));

  // Arrows to draw: known agents only, and only downwards.
  const links = agents.flatMap((agent) =>
    [...new Set(agent.depends_on)]
      .filter((dep) => rowOf.has(dep) && rowOf.get(dep)! < rowOf.get(agent.agent_id)!)
      .map((dep) => ({ from: dep, to: agent.agent_id }))
  );
  // Arrows from one agent share a lane; this is the last row each passes.
  const passesUntil = new Map<string, number>();
  for (const { from, to } of links) {
    passesUntil.set(from, Math.max(passesUntil.get(from) ?? 0, rowOf.get(to)! - 1));
  }

  // Middle of a card, or of an agent's lane, in a given row.
  const centers: Map<string, number>[] = [];
  const centerAt = (id: string, row: number) => centers[row]?.get(id);
  const cards = new Map<string, Point>();
  let width = 0;

  rows.forEach((row, rowIndex) => {
    const items = [
      ...row.map((agent) => ({
        id: agent.agent_id,
        size: CARD_WIDTH,
        from: links.filter((link) => link.to === agent.agent_id).map((link) => link.from),
      })),
      ...[...passesUntil]
        .filter(([id, last]) => rowOf.get(id)! < rowIndex && rowIndex <= last)
        .map(([id]) => ({ id, size: LANE_WIDTH, from: [id] })),
    ].map((item, index) => {
      const above = item.from.flatMap((id) => centerAt(id, rowIndex - 1) ?? []);
      return { ...item, wanted: above.length > 0 ? above.reduce((sum, x) => sum + x, 0) / above.length : index };
    });
    items.sort((a, b) => a.wanted - b.wanted);

    const rowWidth = items.reduce((sum, item) => sum + item.size, 0) + (items.length - 1) * GAP_X;
    width = Math.max(width, rowWidth);
    centers[rowIndex] = new Map();
    let x = -rowWidth / 2;
    for (const item of items) {
      centers[rowIndex].set(item.id, x + item.size / 2);
      if (item.size === CARD_WIDTH) cards.set(item.id, { x, y: rowIndex * (CARD_HEIGHT + GAP_Y) });
      x += item.size + GAP_X;
    }
  });

  const routes = new Map<string, Point[]>();
  for (const { from, to } of links) {
    const points: Point[] = [];
    for (let row = rowOf.get(from)! + 1; row < rowOf.get(to)!; row++) {
      const top = row * (CARD_HEIGHT + GAP_Y);
      const x = centerAt(from, row)!;
      // Straight down the lane; the curves stay in the gaps between rows.
      points.push({ x, y: top }, { x, y: top + CARD_HEIGHT });
    }
    routes.set(edgeId(from, to), points);
  }
  return { cards, routes, width, height: rows.length * CARD_HEIGHT + Math.max(0, rows.length - 1) * GAP_Y };
}

/** An SVG path through the points: curves across the gaps between rows,
 * straight lines alongside cards. */
export function routePath(points: Point[]): string {
  return points
    .map(({ x, y }, index) => {
      if (index === 0) return `M ${x} ${y}`;
      const before = points[index - 1];
      if (before.x === x) return `L ${x} ${y}`;
      const middle = (before.y + y) / 2;
      return `C ${before.x} ${middle} ${x} ${middle} ${x} ${y}`;
    })
    .join(" ");
}
