/**
 * Expected vs actual tokens and time, per agent and for the run (Story 3.5).
 *
 * Expected is the approved estimate each agent ran with. It covers planned
 * context (input) only, so actual is shown as a total with its in/out split.
 * Actual never includes cancelled tokens, which keep their own line. Plain
 * figures only: nothing here warns, colours or caps an overrun.
 */

import { useEffect, useState } from "react";

import { formatDuration, formatTokenCount } from "@/lib/format";
import { isRunFinished, TERMINAL_STATUSES, type RunAgentView, type RunView } from "@/lib/runs-api";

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

function seconds(from: string, to: number): number | null {
  const value = (to - Date.parse(from)) / 1000;
  return Number.isFinite(value) ? Math.max(0, value) : null;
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

/** Whether this agent's timer is ticking. */
export function isTiming(agent: RunAgentView): boolean {
  return Boolean(agent.started_at) && !agent.finished_at && !(agent.status && TERMINAL_STATUSES.has(agent.status));
}

export interface Telemetry {
  tokens: string;
  time: string | null;
  cancelled: string | null;
}

export function agentTelemetry(agent: RunAgentView, now: number): Telemetry {
  const cancelled = cancelledLine(cancelledOf(agent));
  if (agent.kept_from) return { tokens: REUSED, time: null, cancelled };
  const tokens = `Tokens: ${actualTokens(agent.input_tokens, agent.output_tokens, Boolean(agent.tokens_estimated))} · ${estimated(
    agent.estimated_tokens == null ? null : formatTokenCount(agent.estimated_tokens)
  )}`;
  let elapsed: string;
  if (agent.status === null) {
    elapsed = "not started";
  } else if (!agent.started_at) {
    elapsed = "not run";
  } else if (agent.finished_at) {
    const spent = seconds(agent.started_at, Date.parse(agent.finished_at));
    elapsed = spent === null ? NONE_YET : `${agent.status === "cancelled" ? "stopped after" : "done in"} ${formatDuration(spent)}`;
  } else if (isTiming(agent)) {
    const spent = seconds(agent.started_at, now);
    elapsed = spent === null ? NONE_YET : formatDuration(spent);
  } else {
    elapsed = NONE_YET;
  }
  const time = `Time: ${elapsed} · ${estimated(
    agent.estimated_duration_seconds == null ? null : formatDuration(agent.estimated_duration_seconds)
  )}`;
  return { tokens, time, cancelled };
}

/** Tokens used and time elapsed as two bare figures, for a stat row (the
 * trouble drawer, Story 3.7). */
export function agentStats(agent: RunAgentView, now: number): { tokens: string; time: string } {
  const atLeast = agent.tokens_estimated ? "at least " : "";
  const tokens = hasTokens(agent)
    ? `${atLeast}${((agent.input_tokens ?? 0) + (agent.output_tokens ?? 0)).toLocaleString()}`
    : NONE_YET;
  const end = agent.finished_at ? Date.parse(agent.finished_at) : now;
  const spent = agent.started_at ? seconds(agent.started_at, end) : null;
  return { tokens, time: spent === null ? NONE_YET : formatDuration(spent) };
}

/** Whether the run's timer is ticking. */
export function isRunTiming(run: RunView): boolean {
  return !isRunFinished(run) && run.agents.some((a) => !a.kept_from && a.started_at);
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
  const times = (pick: (a: RunAgentView) => string | null) =>
    counted.map((a) => {
      const value = pick(a);
      return value ? Date.parse(value) : NaN;
    }).filter(Number.isFinite);
  const starts = times((a) => a.started_at);
  const ends = times((a) => a.finished_at);
  let elapsed: string;
  if (starts.length === 0) {
    elapsed = "not started";
  } else {
    const first = Math.min(...starts);
    let end: number = now;
    if (isRunFinished(run)) {
      // Until the run's own end is saved, its last agent's end stands in.
      const runEnd = run.finished_at ? Date.parse(run.finished_at) : NaN;
      end = Number.isFinite(runEnd) ? runEnd : ends.length ? Math.max(...ends) : NaN;
    }
    elapsed = Number.isFinite(end) ? formatDuration(Math.max(0, (end - first) / 1000)) : NONE_YET;
  }
  return {
    tokens: `Tokens: ${actual} · ${estimated(
      tokenEstimates.length ? formatTokenCount(sum(tokenEstimates.map((a) => a.estimated_tokens))) : null
    )}`,
    time: `Time: ${elapsed} · ${estimated(
      timeEstimates.length ? formatDuration(sum(timeEstimates.map((a) => a.estimated_duration_seconds))) : null
    )}`,
    cancelled: cancelledLine(sum(counted.map(cancelledOf))),
    reused: run.agents.length - counted.length,
  };
}
