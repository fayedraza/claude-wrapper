import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { test, expect } from '@playwright/test';
import { agentTiming, runTiming, type AgentTimes } from '../../frontend/lib/timing';

// Working time apart from time waited on the developer: the frontend's rule
// on the same cases as the engine's (backend/tests/engine/test_timing.py).
// No page and no server: the rule is plain code.

const here = path.dirname(fileURLToPath(import.meta.url));
const CASES = JSON.parse(
  readFileSync(path.join(here, '../../backend/tests/engine/fixtures/timing_cases.json'), 'utf8'),
) as {
  base: string;
  cases: {
    name: string;
    now: number;
    end: number;
    run_finished?: boolean;
    agents: { started_at: Raw; finished_at: Raw; pauses?: unknown[] }[];
    expect_agents: ({ working: number; waited: number; paused: boolean } | null)[];
    expect_run: { working: number; waited: number; paused: boolean } | null;
  }[];
};

/** A fixture time: seconds after `base`, a string as written, or null. */
type Raw = number | string | null;

const base = Date.parse(CASES.base);
const ms = (offset: number) => base + offset * 1000;
const time = (raw: Raw) => (raw === null || typeof raw === 'string' ? raw : new Date(ms(raw)).toISOString());
const rounded = (t: { working: number; waited: number; paused: boolean } | null) =>
  t && { working: Math.round(t.working * 1000) / 1000, waited: Math.round(t.waited * 1000) / 1000, paused: t.paused };

test.describe('Working time: the rule shared with the engine', () => {
  for (const c of CASES.cases) {
    test(`[P0] ${c.name}`, () => {
      const agents = c.agents.map((a) => ({
        started_at: time(a.started_at),
        finished_at: time(a.finished_at),
        ...(a.pauses ? { pauses: a.pauses.map((p) => (Array.isArray(p) ? p.map((x) => time(x as Raw)) : p)) } : {}),
      })) as AgentTimes[];
      const runEnd = c.run_finished ? ms(c.end) : null;
      expect(agents.map((a) => rounded(agentTiming(a, ms(c.now), runEnd)))).toEqual(c.expect_agents);
      expect(rounded(runTiming(agents, ms(c.end), Boolean(c.run_finished)))).toEqual(c.expect_run);
    });
  }
});
