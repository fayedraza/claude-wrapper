/**
 * Expected vs actual tokens and time, per agent and for the run (Story 3.5).
 *
 * Expected is the approved estimate each agent ran with, input and output
 * together; actual is shown as a total with its in/out split. The run's
 * expected time is its longest dependency chain, since independent agents
 * run in parallel. Actual never includes cancelled tokens, which keep their
 * own line. Actual time is working time: time spent waiting on the developer
 * (a pause) is left out and shown on its own as "waited … for you"
 * (`lib/timing.ts`). Plain figures only: nothing here warns, colours or caps
 * an overrun.
 */

import { useEffect, useState } from "react";

import { formatDuration, formatTokenCount } from "@/lib/format";
import { isRunFinished, TERMINAL_STATUSES, type RunAgentView, type RunView } from "@/lib/runs-api";
import { agentTiming, readTime, runTiming, type Timing } from "@/lib/timing";

export const REUSED = "Reused — no new tokens";
export const NO_ESTIMATE = "No estimate";
/** Shown for a figure that doesn't exist yet. */
export const NONE_YET = "—";

/** The current time, updated every second while `active`. */
export function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const tick = () => setNow(Date.now());
    const first = setTimeout(tick, 0);
    const id = setInterval(tick, 1000);
    return () => {
      clearTimeout(first);
      clearInterval(id);
    };
  }, [active]);
  return now;
}

/** Whole seconds waited, rounded as `formatDuration` rounds; 0 hides it. */
function waitedSeconds(timing: Timing | null): number {
  return timing ? Math.round(timing.waited) : 0;
}

/** "waited 3h 0m 0s for you", or null if it waited under half a second. */
export function waitedFor(timing: Timing | null): string | null {
  const waited = waitedSeconds(timing);
  return waited > 0 ? `waited ${formatDuration(waited)} for you` : null;
}

/** The run's end in milliseconds once it has finished (NaN if unknown),
 * else null. Until its own end is saved, its last agent's end stands in. */
export function runEndOf(run: RunView): number | null {
  if (!isRunFinished(run)) return null;
  const runEnd = run.finished_at ? Date.parse(run.finished_at) : NaN;
  if (Number.isFinite(runEnd)) return runEnd;
  const ends = run.agents
    .filter((a) => !a.kept_from)
    .map((a) => (a.finished_at ? Date.parse(a.finished_at) : NaN))
    .filter(Number.isFinite);
  return ends.length ? Math.max(...ends) : NaN;
}

/** Working time, and "paused" while its clock is stopped. */
function working(timing: Timing): string {
  return `${formatDuration(timing.working)}${timing.paused ? ", paused" : ""}`;
}

function timeLine(elapsed: string, estimate: number | null | undefined, timing: Timing | null): string {
  const waited = waitedFor(timing);
  return `Time: ${elapsed} · ${estimated(estimate == null ? null : formatDuration(estimate))}${waited ? ` · ${waited}` : ""}`;
}

export function estimated(value: string | null): string {
  return value === null ? NO_ESTIMATE : `estimated ${value}`;
}

function hasTokens(agent: RunAgentView): boolean {
  return agent.input_tokens != null || agent.output_tokens != null;
}

function actualTokens(input: number | null | undefined, output: number | null | undefined, lowerBound: boolean): string {
  if (input == null && output == null) return NONE_YET;
  const atLeast = lowerBound ? "at least " : "";
  const total = (input ?? 0) + (output ?? 0);
  return `${atLeast}${formatTokenCount(total)} (in ${formatTokenCount(input ?? 0)} · out ${atLeast}${formatTokenCount(output ?? 0)})`;
}

function cancelledLine(total: number): string | null {
  return total > 0 ? `at least ${total.toLocaleString()} tokens cancelled` : null;
}

export function cancelledOf(agent: RunAgentView): number {
  return (agent.cancelled_input_tokens ?? 0) + (agent.cancelled_output_tokens ?? 0);
}

/** Whether this agent's timer is ticking. `runEnd`: see `runEndOf`; a
 * finished run's agents never tick. */
export function isTiming(agent: RunAgentView, runEnd: number | null = null): boolean {
  return (
    runEnd === null &&
    Boolean(agent.started_at) &&
    !agent.finished_at &&
    !(agent.status && TERMINAL_STATUSES.has(agent.status))
  );
}

export interface Telemetry {
  tokens: string;
  time: string | null;
  cancelled: string | null;
}

/** `runEnd`: see `runEndOf`. An agent with no end of its own on a finished
 * run measures to the run's end, and is not paused. */
export function agentTelemetry(agent: RunAgentView, now: number, runEnd: number | null = null): Telemetry {
  const cancelled = cancelledLine(cancelledOf(agent));
  if (agent.kept_from) return { tokens: REUSED, time: null, cancelled };
  const tokens = `Tokens: ${actualTokens(agent.input_tokens, agent.output_tokens, Boolean(agent.tokens_estimated))} · ${estimated(
    agent.estimated_tokens == null ? null : formatTokenCount(agent.estimated_tokens)
  )}`;
  const timing = agentTiming(agent, now, runEnd);
  let elapsed: string;
  if (agent.status === null) {
    elapsed = "not started";
  } else if (!agent.started_at) {
    elapsed = "not run";
  } else if (agent.finished_at) {
    elapsed =
      timing === null
        ? NONE_YET
        : `${agent.status === "cancelled" ? "stopped after" : "done in"} ${formatDuration(timing.working)}`;
  } else if (isTiming(agent) || runEnd !== null) {
    elapsed = timing === null ? NONE_YET : working(timing);
  } else {
    elapsed = NONE_YET;
  }
  return { tokens, time: timeLine(elapsed, agent.estimated_duration_seconds, timing), cancelled };
}

/** Tokens used, working time and time waited for the developer as bare
 * figures, for a stat row (the trouble drawer, Story 3.7). `waited` is null
 * exactly when `waitedFor` hides it. */
export function agentStats(
  agent: RunAgentView,
  now: number,
  runEnd: number | null = null
): { tokens: string; time: string; waited: string | null } {
  const atLeast = agent.tokens_estimated ? "at least " : "";
  const tokens = hasTokens(agent)
    ? `${atLeast}${((agent.input_tokens ?? 0) + (agent.output_tokens ?? 0)).toLocaleString()}`
    : NONE_YET;
  const timing = agentTiming(agent, now, runEnd);
  const waited = waitedSeconds(timing);
  return {
    tokens,
    time: timing === null ? NONE_YET : formatDuration(timing.working),
    waited: waited > 0 ? formatDuration(waited) : null,
  };
}

/** Whether the run's timer is ticking. */
export function isRunTiming(run: RunView): boolean {
  return !isRunFinished(run) && run.agents.some((a) => !a.kept_from && a.started_at);
}

/** The longest chain of estimated durations through `depends_on`, over
 * `agents` only. An agent without an estimate counts as 0s, and chains
 * through it continue. A dependency not in `agents` (a reused agent) counts
 * as finished at 0s: its own dependencies are not followed. */
export function longestPathSeconds(agents: RunAgentView[]): number {
  const byId = new Map(agents.map((a) => [a.agent_id, a]));
  const finish = new Map<string, number>();
  const visiting = new Set<string>();
  const finishOf = (id: string): number => {
    const known = finish.get(id);
    if (known !== undefined) return known;
    const agent = byId.get(id);
    // Outside the counted agents, or a cycle (never in a validated plan).
    if (!agent || visiting.has(id)) return 0;
    visiting.add(id);
    const start = Math.max(0, ...agent.depends_on.map(finishOf));
    visiting.delete(id);
    const end = start + (agent.estimated_duration_seconds ?? 0);
    finish.set(id, end);
    return end;
  };
  return Math.max(0, ...agents.map((a) => finishOf(a.agent_id)));
}

export interface RunTelemetry extends Telemetry {
  /** How many reused agents the totals leave out. */
  reused: number;
}

/** Totals for the run. Reused agents spent nothing in it, so they are left
 * out of both sides. */
export function runTelemetry(run: RunView, now: number): RunTelemetry {
  const counted = run.agents.filter((a) => !a.kept_from);
  const withTokens = counted.filter(hasTokens);
  const sum = (values: (number | null | undefined)[]) => values.reduce<number>((total, v) => total + (v ?? 0), 0);
  const actual =
    withTokens.length === 0
      ? actualTokens(null, null, false)
      : actualTokens(
          sum(withTokens.map((a) => a.input_tokens)),
          sum(withTokens.map((a) => a.output_tokens)),
          withTokens.some((a) => a.tokens_estimated)
        );
  const tokenEstimates = counted.filter((a) => a.estimated_tokens != null);
  const timeEstimates = counted.filter((a) => a.estimated_duration_seconds != null);
  // Reused agents ran in an earlier run; their times don't belong here.
  const started = counted.some((a) => readTime(a.started_at) !== null);
  let elapsed: string;
  let timing: Timing | null = null;
  if (!started) {
    elapsed = "not started";
  } else {
    const runEnd = runEndOf(run);
    // A finished run is never "paused".
    timing = runTiming(counted, runEnd ?? now, runEnd !== null);
    elapsed = timing === null ? NONE_YET : working(timing);
  }
  return {
    tokens: `Tokens: ${actual} · ${estimated(
      tokenEstimates.length ? formatTokenCount(sum(tokenEstimates.map((a) => a.estimated_tokens))) : null
    )}`,
    time: timeLine(elapsed, timeEstimates.length ? longestPathSeconds(counted) : null, timing),
    cancelled: cancelledLine(sum(counted.map(cancelledOf))),
    reused: run.agents.length - counted.length,
  };
}
