import type { ContextGraphNode } from "@/lib/meta-planner-api";

export type NodeState = "current" | "stopped" | "passed" | "upcoming" | "not_reported";

/** What the drawn graph needs to know about the agent's progress. Worked out
 * once, by `AgentContextGraph`, so the cards and the drawing always agree. */
export interface DrawnProgress {
  /** Each node's state and its words. */
  states: Map<string, { state: NodeState; label: string }>;
  /** The order the agent entered nodes in, repeats included. */
  sequence: string[];
  /** Nodes entered that were not on the planned path. */
  offPlan: Set<string>;
  /** Planned nodes entered when they were not next on the plan. */
  outOfOrder: Set<string>;
  /** The node the plane is on; null for none. */
  planeAt: string | null;
  /** The agent completed: the plane has landed. */
  landed: boolean;
}

export interface ContextGraphProps {
  agentId: string;
  nodes: ContextGraphNode[];
  flightPath: string[];
  /** Null on the plan screen and for agents with nothing to show: the plan
   * only, no plane. */
  progress: DrawnProgress | null;
  /** Given more room: in the View graph panel. */
  tall?: boolean;
}
