import type { Page, Route } from '@playwright/test';
import { expect } from '@playwright/test';

// A run whose live updates the test pushes itself, shared by the specs that
// show a run. Ordinary backend calls are mocked with page.route(); the update
// stream is a fake, because page.route() can only answer with a complete
// body. No real Claude call and no Redis are involved.

function agent(node_id: string, parent_id: string | null, depends_on: string[]) {
  return {
    node_id,
    parent_id,
    responsibility: `${node_id} work`,
    depends_on,
    nodes: [],
    flight_path: [],
    estimated_tokens: 500,
    estimated_duration_seconds: 2,
    estimated_cost_usd: 0.001,
  };
}

export const plan = {
  plan_id: 'plan-1',
  intent: 'add OAuth2 login',
  agents: [agent('main', null, []), agent('api-worker', 'main', ['main']), agent('docs-worker', 'main', [])],
  aggregate_estimated_tokens: 1500,
  aggregate_estimated_duration_seconds: 4,
  aggregate_estimated_cost_usd: 0.003,
};

export const contextNodes = [
  { node_id: 'code', topic: 'Auth module', source: 'codebase_file', source_ref: 'backend/auth.py', neighbors: [], required: true, status: null, telemetry: null, live_stream: null, checkpoint_ref: null },
];

export type Status = 'waiting_input' | 'executing' | 'trouble' | 'completed' | 'failed' | 'cancelled' | null;

export function view(statuses: Record<string, Status>, runStatus: string, extra: Record<string, Partial<Record<string, unknown>>> = {}) {
  return {
    run_id: 'run-1',
    plan_id: 'plan-1',
    intent: 'add OAuth2 login',
    model: 'claude-sonnet-5-5',
    status: runStatus,
    created_at: '2026-12-15T10:00:00Z',
    finished_at: null,
    agents: plan.agents.map((a) => {
      const status = statuses[a.node_id] ?? null;
      const done = status === 'completed';
      return {
        agent_id: a.node_id,
        responsibility: a.responsibility,
        depends_on: a.depends_on,
        nodes: a.node_id === 'main' ? contextNodes : [],
        status,
        result: done ? `${a.node_id} finished its part` : null,
        error: null,
        input_tokens: done ? 1200 : null,
        output_tokens: done ? 300 : null,
        started_at: status ? '2026-12-15T10:00:00Z' : null,
        // The approved estimate, as in the plan (Story 3.5).
        estimated_tokens: a.estimated_tokens,
        estimated_duration_seconds: a.estimated_duration_seconds,
        finished_at: done || status === 'failed' || status === 'cancelled' ? '2026-12-15T10:00:04Z' : null,
        ...(extra[a.node_id] ?? {}),
      };
    }),
  };
}

export const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

interface FakeStream {
  opens: number;
  closedByPage: number;
  failing: boolean;
  current: string | null;
  controllers: ReadableStreamDefaultController<Uint8Array>[];
}

/** Runs in the page: answers the live update request with a stream that
 * starts with the current run and stays open until dropped or aborted. */
function installFakeStream() {
  const fake: FakeStream = { opens: 0, closedByPage: 0, failing: false, current: null, controllers: [] };
  (window as unknown as { fakeStream: FakeStream }).fakeStream = fake;
  const realFetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    if (!String(input).endsWith('/api/runs/run-1/events')) return realFetch(input, init);
    fake.opens += 1;
    if (fake.failing) {
      return new Response(
        JSON.stringify({ error_code: 'runs.store_unavailable', message: 'Run storage (Redis) is not reachable.', node_id: null }),
        { status: 503 },
      );
    }
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        fake.controllers.push(controller);
        if (fake.current) controller.enqueue(new TextEncoder().encode(fake.current));
        init?.signal?.addEventListener('abort', () => {
          if (!fake.controllers.includes(controller)) return;
          fake.controllers = fake.controllers.filter((c) => c !== controller);
          fake.closedByPage += 1;
          controller.error(new DOMException('Aborted', 'AbortError'));
        });
      },
    });
    return new Response(body, { status: 200 });
  };
}

export class LiveRun {
  constructor(private readonly page: Page) {}

  /** Push a run snapshot, split mid-message as a real network might. `end`
   * closes the stream afterwards, as the backend does for a finished run. */
  async send(run: unknown, { end = false } = {}) {
    await this.page.evaluate(
      ([text, close]) => {
        const fake = (window as unknown as { fakeStream: FakeStream }).fakeStream;
        fake.current = text as string;
        const bytes = new TextEncoder().encode(`: keep-alive\n\n${text}`);
        for (const controller of fake.controllers) {
          controller.enqueue(bytes.slice(0, 40));
          controller.enqueue(bytes.slice(40));
          if (close) controller.close();
        }
        if (close) fake.controllers = [];
      },
      [`event: run\ndata: ${JSON.stringify(run)}\n\n`, end] as const,
    );
  }

  async drop() {
    await this.page.evaluate(() => {
      const fake = (window as unknown as { fakeStream: FakeStream }).fakeStream;
      for (const controller of fake.controllers) controller.error(new TypeError('network error'));
      fake.controllers = [];
    });
  }

  /** What the backend sends when Redis fails mid-stream: the standard error
   * envelope, then the end of the stream. */
  async fail(message: string) {
    await this.page.evaluate((text) => {
      const fake = (window as unknown as { fakeStream: FakeStream }).fakeStream;
      for (const controller of fake.controllers) {
        controller.enqueue(new TextEncoder().encode(text));
        controller.close();
      }
      fake.controllers = [];
    }, `event: error\ndata: ${JSON.stringify({ error_code: 'runs.store_unavailable', message, node_id: null })}\n\n`);
  }

  async setTabHidden(hidden: boolean) {
    await this.page.evaluate((value) => {
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => value });
      document.dispatchEvent(new Event('visibilitychange'));
    }, hidden);
  }

  async setFailing(failing: boolean) {
    await this.page.evaluate((value) => {
      (window as unknown as { fakeStream: FakeStream }).fakeStream.failing = value;
    }, failing);
  }

  state() {
    return this.page.evaluate(() => {
      const { opens, closedByPage, controllers } = (window as unknown as { fakeStream: FakeStream }).fakeStream;
      return { opens, closedByPage, open: controllers.length };
    });
  }
}

interface StartOptions {
  /** Custom POST /api/runs handler (e.g. to hold the start open). */
  onStart?: (route: Route) => Promise<void>;
  /** Wait for the run view after clicking Approve & Run (default true). */
  expectRunView?: boolean;
  /** Stop the faked page clock at this time (default: now, running). */
  clockTime?: string;
}

/** Plans, approves and starts a run, then pushes `first`. The page clock is
 * faked, so reconnect delays pass only via `page.clock.runFor`. */
export async function startRun(page: Page, first: unknown, options: StartOptions & { end?: boolean } = {}) {
  if (options.clockTime) {
    // Stopped at that time, so elapsed time moves only via page.clock.
    await page.clock.install({ time: Date.parse(options.clockTime) - 1000 });
    await page.clock.pauseAt(Date.parse(options.clockTime));
  } else {
    await page.clock.install();
  }
  await page.addInitScript(installFakeStream);
  await page.route('**/api/meta-planner/decompose', (route: Route) => route.fulfill(json(plan)));
  await page.route('**/api/preflight/checklist', (route: Route) =>
    route.fulfill(json({ agents: plan.agents.map((a) => ({ agent_id: a.node_id, items: [] })) })),
  );
  await page.route('**/api/runs', (route: Route) =>
    options.onStart ? options.onStart(route) : route.fulfill(json({ run_id: 'run-1' })),
  );

  await page.goto('/');
  const live = new LiveRun(page);
  await page.getByLabel('Describe the task you want to get done').fill('add OAuth2 login');
  await page.getByRole('button', { name: 'Decompose task' }).click();
  await page.getByRole('button', { name: 'Review access', exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Approve & Run' }).click();
  if (options.expectRunView !== false) {
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeVisible();
    await expect.poll(async () => (await live.state()).open).toBe(1);
    await live.send(first, { end: options.end });
  }
  return live;
}

// Story 4.1c: an approved MCP node for `server`, a call running now, and a
// recorded call.
export function mcpNode(server: string) {
  return {
    ...contextNodes[0],
    node_id: `mcp-${server}`,
    topic: `${server} server`,
    source: 'mcp',
    source_ref: server,
    mcp_server: { name: server, scope: 'user', tools: [], uses_credentials: false },
  };
}

export function activeCall(server: string, tool: string, startedAt: string, canMakeChanges = false) {
  return { server, tool, can_make_changes: canMakeChanges, started_at: startedAt };
}

export function toolCall(server: string, tool: string, outcome: 'ok' | 'error' | 'refused' | 'cancelled') {
  return {
    server,
    tool,
    can_make_changes: false,
    input_summary: '{"query": "login"}',
    outcome,
    result_summary: 'found: login',
    duration_seconds: 1,
    at: '2026-12-21T10:00:00Z',
  };
}
