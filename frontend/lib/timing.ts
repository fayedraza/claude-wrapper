/**
 * Working time, apart from time spent waiting on the developer.
 *
 * An agent records each pause (trouble, or any later wait on the developer)
 * as `[start, end]`; `end` is null while it is open.
 *
 * - An agent's working time is its end (finish, or now while it runs) minus
 *   its start minus its pauses. An open pause counts up to that end.
 * - A run's working time is its wall time (first agent start to the run's
 *   end) minus the time it was blocked only on the developer: at least one
 *   pause open and no agent working.
 * - A gap when no agent is active at all has no pause open, so it counts as
 *   working time.
 * - A backend restart while an agent is paused: the downtime counts as
 *   waiting, since the pause stays open until recovery closes it.
 * - Once the run has finished, an agent with no finish of its own measures
 *   to the run's end, and neither it nor the run is "paused" any more.
 *
 * Malformed data: an entry with a missing or null end is open; an entry
 * whose start or end can't be read as an ISO time is ignored; an agent whose
 * `started_at` can't be read has no time and is left out of the run (an
 * unreadable `finished_at` reads as none).
 *
 * The same rule as the engine's `engine/timing.py`; both are tested on
 * `backend/tests/engine/fixtures/timing_cases.json`. No imports, so the
 * tests can load it directly.
 */

export type Pause = [string, string | null];

export interface AgentTimes {
  started_at: string | null;
  finished_at: string | null;
  /** Missing for runs from before pauses were recorded: none. */
  pauses?: Pause[] | null;
}

export interface Timing {
  /** Seconds. */
  working: number;
  waited: number;
  /** A pause is open at the end measured to. */
  paused: boolean;
}

type Interval = [number, number];
type Readable = [number, number | null];

// The ISO form both sides accept (Date.parse alone is looser than Python).
const ISO = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)$/;

/** An ISO time in seconds, or null if it can't be read. */
export function readTime(value: unknown): number | null {
  if (typeof value !== "string" || !ISO.test(value)) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms / 1000 : null;
}

function merged(intervals: Interval[]): Interval[] {
  const sorted = intervals.filter(([a, b]) => b > a).sort((x, y) => x[0] - y[0] || x[1] - y[1]);
  const out: Interval[] = [];
  for (const [a, b] of sorted) {
    const last = out[out.length - 1];
    if (last && a <= last[1]) last[1] = Math.max(last[1], b);
    else out.push([a, b]);
  }
  return out;
}

/** Each readable pause; end null while it is open. */
function readable(pauses: unknown): Readable[] {
  if (!Array.isArray(pauses)) return [];
  const out: Readable[] = [];
  for (const pause of pauses) {
    if (!Array.isArray(pause) || pause.length === 0) continue;
    const opened = readTime(pause[0]);
    const rawEnd: unknown = pause.length > 1 ? pause[1] : null;
    const closed = rawEnd === null || rawEnd === undefined ? null : readTime(rawEnd);
    if (opened === null || (rawEnd !== null && rawEnd !== undefined && closed === null)) continue;
    out.push([opened, closed]);
  }
  return out;
}

/** Pauses clipped to [start, end]; an open pause runs to `end`. */
function clipped(pauses: Readable[], start: number, end: number): Interval[] {
  return merged(pauses.map(([a, b]) => [Math.max(a, start), Math.min(b === null ? end : b, end)]));
}

const isOpen = (pauses: Readable[]) => pauses.some(([, b]) => b === null);

/** Null if the agent never started (or its start can't be read). `now` and
 * `runEnd` (the run's end, once the run has finished) are in milliseconds,
 * like `Date.now()`. */
export function agentTiming(agent: AgentTimes, now: number, runEnd: number | null = null): Timing | null {
  const start = readTime(agent.started_at);
  if (start === null) return null;
  const pauses = readable(agent.pauses);
  const finish = readTime(agent.finished_at);
  const end = Math.max(start, finish ?? (runEnd !== null ? runEnd / 1000 : now / 1000));
  if (!Number.isFinite(end)) return null;
  const waited = clipped(pauses, start, end).reduce((total, [a, b]) => total + (b - a), 0);
  const paused = finish === null && runEnd === null && isOpen(pauses);
  return { working: Math.max(0, end - start - waited), waited, paused };
}

/** The run's working and waited time up to `end` (milliseconds), over the
 * agents counted in it. Null if none of them started. `finished`: the run
 * has ended, so it is never "paused". */
export function runTiming(agents: AgentTimes[], end: number, finished = false): Timing | null {
  const starts = agents
    .map((agent) => ({ start: readTime(agent.started_at), agent }))
    .filter((s): s is { start: number; agent: AgentTimes } => s.start !== null);
  if (starts.length === 0 || !Number.isFinite(end)) return null;
  const first = Math.min(...starts.map((s) => s.start));
  const last = Math.max(first, end / 1000);
  const spans = starts.map(({ start, agent }) => {
    const finish = readTime(agent.finished_at);
    const stop = Math.max(start, finish === null ? last : Math.min(last, finish));
    const pauses = readable(agent.pauses);
    return { start, stop, pauses: clipped(pauses, start, stop), open: finish === null && isOpen(pauses) };
  });
  const openPause = !finished && spans.some((s) => s.open);
  const cuts = [...new Set([first, last, ...spans.flatMap((s) => [s.start, s.stop, ...s.pauses.flat()])])].sort((x, y) => x - y);
  // No time has passed: paused if a pause is open right now.
  if (cuts.length < 2) return { working: 0, waited: 0, paused: openPause };
  let waited = 0;
  let pausedAtEnd = false;
  for (let i = 0; i + 1 < cuts.length; i++) {
    const [a, b] = [cuts[i], cuts[i + 1]];
    if (!(first <= a && a < b && b <= last)) continue;
    const mid = (a + b) / 2;
    const paused = spans
      .filter((s) => s.start <= mid && mid < s.stop)
      .map((s) => s.pauses.some(([p0, p1]) => p0 <= mid && mid < p1));
    const blocked = paused.some(Boolean) && paused.every(Boolean);
    if (blocked) waited += b - a;
    if (b === last) pausedAtEnd = blocked;
  }
  return { working: Math.max(0, last - first - waited), waited, paused: pausedAtEnd && openPause };
}
