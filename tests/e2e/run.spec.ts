import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';

// Stories 3.1b and 3.2: Approve & Run starts the run and the page follows it
// live. Ordinary backend calls are mocked with page.route(); the live update
// stream is a fake the test pushes to, because page.route() can only answer
// with a complete body. No real Claude call and no Redis are involved.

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

const plan = {
  plan_id: 'plan-1',
  intent: 'add OAuth2 login',
  agents: [agent('main', null, []), agent('api-worker', 'main', ['main']), agent('docs-worker', 'main', [])],
  aggregate_estimated_tokens: 1500,
  aggregate_estimated_duration_seconds: 6,
  aggregate_estimated_cost_usd: 0.003,
};

const contextNodes = [
  { node_id: 'code', topic: 'Auth module', source: 'codebase_file', source_ref: 'backend/auth.py', neighbors: [], required: true, status: null, telemetry: null, live_stream: null, checkpoint_ref: null },
];

type Status = 'waiting_input' | 'executing' | 'completed' | 'failed' | 'cancelled' | null;

function view(statuses: Record<string, Status>, runStatus: string, extra: Record<string, Partial<Record<string, unknown>>> = {}) {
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
        finished_at: done || status === 'failed' || status === 'cancelled' ? '2026-12-15T10:00:04Z' : null,
        ...(extra[a.node_id] ?? {}),
      };
    }),
  };
}

const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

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

class LiveRun {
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
}

/** Plans, approves and starts a run, then pushes `first`. The page clock is
 * faked, so reconnect delays pass only via `page.clock.runFor`. */
async function startRun(page: Page, first: unknown, options: StartOptions & { end?: boolean } = {}) {
  await page.clock.install();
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

const row = (page: Page, id: string) => page.getByTestId(`run-agent-${id}`);
// Scoped to the run view: Next.js has its own (empty) route-announcer alert.
const runAlert = (page: Page) => page.getByRole('region', { name: 'Run' }).getByRole('alert');

// Tests that deliberately return 5xx opt out of the network-error monitor.
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

const summary = (page: Page, id: string) => row(page, id).getByTestId('agent-summary');

const allDone = view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed');

test.describe('Live task list', () => {
  test('[P0] rows follow the run without any timer, then the page stops asking', async ({ page }) => {
    const live = await startRun(page, view({}, 'executing'));

    await log.step('Planned first');
    await expect(page.getByText('claude-sonnet-5-5')).toBeVisible();
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'planned');
    await expect(row(page, 'main').getByText('planned', { exact: true })).toBeVisible();
    await expect(summary(page, 'main')).toHaveText('Up next: main work');
    await expect(summary(page, 'api-worker')).toHaveText('After main: api-worker work');
    await expect(page.getByText('Running: 0 of 3 agents finished.')).toBeVisible();

    await log.step('Then executing, with no clock movement');
    await live.send(view({ main: 'executing', 'docs-worker': 'completed' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');
    await expect(summary(page, 'main')).toHaveText('Working on: main work');
    await expect(page.getByText('Running: 1 of 3 agents finished.')).toBeVisible();

    await log.step('Then completed');
    await live.send(allDone, { end: true });
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'completed');
    await expect(summary(page, 'api-worker')).toHaveText('api-worker finished its part');
    await expect(row(page, 'main').getByText('1,500 tokens')).toBeVisible();
    await expect(page.getByText('Run finished: 3 completed, 0 failed, 0 cancelled.')).toBeVisible();

    await log.step('A finished run is never requested again');
    const { opens } = await live.state();
    await page.clock.runFor(60_000);
    await expect(page.getByText('Run finished', { exact: false })).toBeVisible();
    expect((await live.state()).opens).toBe(opens);
  });

  test('[P0] a failed agent shows its message and its dependent is cancelled', async ({ page }) => {
    await startRun(
      page,
      view({ main: 'failed', 'api-worker': 'cancelled', 'docs-worker': 'completed' }, 'failed', {
        main: { error: 'Connection error.' },
        'api-worker': { error: 'Not run because a dependency did not complete.' },
      }),
      { end: true },
    );

    await expect(row(page, 'main').getByText('failed', { exact: true })).toBeVisible();
    await expect(summary(page, 'main')).toHaveText('Connection error.');
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'cancelled');
    await expect(summary(page, 'api-worker')).toHaveText('Not run because a dependency did not complete.');
    await expect(page.getByText('Run finished: 1 completed, 1 failed, 1 cancelled.')).toBeVisible();
  });

  test('[P0] the result and the context open on demand, by keyboard', async ({ page }) => {
    const live = await startRun(
      page,
      view({ main: 'completed', 'api-worker': 'executing' }, 'executing', {
        main: { result: '## **Plan** ready\n\nSecond paragraph.' },
      }),
    );

    await expect(summary(page, 'main')).toHaveText('Plan ready');
    await expect(page.getByText('Second paragraph.')).toBeHidden();
    await expect(page.getByRole('button', { name: 'Show result from api-worker' })).toHaveCount(0);

    await page.getByRole('button', { name: 'Show result from main' }).focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('region', { name: 'Result from main' })).toContainText('Second paragraph.');

    await page.getByRole('button', { name: 'View graph for main' }).focus();
    await page.keyboard.press('Enter');
    await expect(row(page, 'main').getByText('Auth module')).toBeVisible();
    await expect(row(page, 'main').getByText('backend/auth.py')).toBeVisible();
    await expect(row(page, 'api-worker').getByText('Auth module')).toHaveCount(0);

    await log.step('An update keeps open sections open');
    await live.send(view({ main: 'completed', 'api-worker': 'completed' }, 'executing'));
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'completed');
    await expect(row(page, 'main').getByText('Auth module')).toBeVisible();

    await page.getByRole('button', { name: 'Hide graph for main' }).click();
    await expect(row(page, 'main').getByText('Auth module')).toHaveCount(0);
  });

  test('[P0] the question badge shows only on an agent waiting for an answer', async ({ page }) => {
    const live = await startRun(page, view({ main: 'waiting_input', 'docs-worker': 'executing' }, 'executing'));

    await expect(row(page, 'main').getByText('? Question')).toBeVisible();
    await expect(row(page, 'main').getByText('waiting on your input', { exact: true })).toBeVisible();
    await expect(page.getByText('? Question')).toHaveCount(1);

    await live.send(view({ main: 'executing', 'docs-worker': 'executing' }, 'executing'));
    await expect(page.getByText('? Question')).toHaveCount(0);
  });

  test('[P0] stopping one agent, by keyboard, cancels what depends on it', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing', 'docs-worker': 'executing' }, 'executing'));
    const posts: string[] = [];
    await page.route('**/api/runs/run-1/agents/*/stop', (route: Route) => {
      posts.push(new URL(route.request().url()).pathname);
      return route.fulfill(json({}));
    });

    await page.getByRole('button', { name: 'Stop main', exact: true }).focus();
    await page.keyboard.press('Enter');
    const stopping = page.getByRole('button', { name: 'Stopping main' });
    await expect(stopping).toHaveText('Stopping…');
    // A second press does nothing.
    await page.keyboard.press('Enter');

    await live.send(
      view({ main: 'cancelled', 'api-worker': 'cancelled', 'docs-worker': 'executing' }, 'executing', {
        main: { error: 'Stopped by you', cancelled_input_tokens: 1200, cancelled_output_tokens: 34 },
        'api-worker': { error: 'Not run because you stopped main.' },
      }),
    );
    await expect(summary(page, 'main')).toHaveText('Stopped by you');
    await expect(row(page, 'main').getByText('at least 1,234 tokens cancelled')).toBeVisible();
    await expect(summary(page, 'api-worker')).toHaveText('Not run because you stopped main.');
    await expect(row(page, 'main').getByRole('button', { name: /^Stop/ })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'View graph for main' })).toBeFocused();
    await expect(page.getByRole('button', { name: 'Stop docs-worker' })).toBeVisible();
    expect(posts).toEqual(['/api/runs/run-1/agents/main/stop']);
  });

  test('[P0] Stop run ends everything', async ({ page }) => {
    const live = await startRun(page, view({ main: 'completed', 'docs-worker': 'executing' }, 'executing'));
    let posts = 0;
    await page.route('**/api/runs/run-1/stop', (route: Route) => {
      posts += 1;
      return route.fulfill(json({}));
    });
    // Finished agents have nothing to stop; one that hasn't started does.
    await expect(row(page, 'main').getByText('Finished, nothing to stop')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Stop main', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Stop api-worker' })).toBeVisible();

    await page.getByRole('button', { name: 'Stop run' }).click();
    await expect(page.getByRole('button', { name: 'Stopping run…' })).toBeVisible();
    await live.send(view({ main: 'completed', 'api-worker': 'cancelled', 'docs-worker': 'cancelled' }, 'cancelled'), { end: true });

    await expect(page.getByText('Run finished: 1 completed, 0 failed, 2 cancelled.')).toBeFocused();
    await expect(page.getByRole('button', { name: /^Stop/ })).toHaveCount(0);
    expect(posts).toBe(1);
  });

  test('[P1] focus survives a Stop button going away without being pressed', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));

    await page.getByRole('button', { name: 'Stop main', exact: true }).focus();
    await live.send(view({ main: 'completed', 'docs-worker': 'executing' }, 'executing'));
    await expect(page.getByRole('button', { name: 'View graph for main' })).toBeFocused();

    await page.getByRole('button', { name: 'Stop run' }).focus();
    await live.send(allDone, { end: true });
    await expect(page.getByText('Run finished: 3 completed, 0 failed, 0 cancelled.')).toBeFocused();
  });

  test('[P0] a stop that fails says so and can be pressed again', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.route('**/stop', (route: Route) =>
      route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'runs.store_unavailable', message: 'Redis is not reachable.', node_id: null }),
      }),
    );

    await page.getByRole('button', { name: 'Stop main', exact: true }).click();
    await expect(row(page, 'main').getByRole('alert')).toHaveText('Not stopped. Redis is not reachable.');
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');
    await expect(page.getByRole('button', { name: 'Stop main', exact: true })).toBeEnabled();

    await page.getByRole('button', { name: 'Stop run' }).click();
    await expect(page.getByText('Run not stopped. Redis is not reachable.')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Stop run' })).toBeEnabled();
  });

  test('[P1] a new intent closes the live updates', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');
    const { opens, closedByPage } = await live.state();

    await page.getByRole('button', { name: 'Decompose task' }).click();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toHaveCount(0);
    await page.clock.runFor(60_000);
    expect(await live.state()).toEqual({ opens, closedByPage: closedByPage + 1, open: 0 });
  });

  test('[P0] dropped updates keep the list and reconnect', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');

    await live.drop();
    await expect(page.getByText('Live updates dropped. Reconnecting…')).toBeVisible();
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');

    await page.clock.runFor(2_000);
    await expect(page.getByText('Running: 0 of 3 agents finished.')).toBeVisible();
    await live.send(allDone, { end: true });
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'completed');
    await expect(runAlert(page)).toHaveCount(0);
  });

  test('[P1] a connection that goes silent is reconnected', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');
    const { opens } = await live.state();

    await page.clock.runFor(20_000);
    await expect(page.getByText('Live updates dropped. Reconnecting…')).toBeVisible();
    await page.clock.runFor(2_000);
    await expect.poll(async () => (await live.state()).opens).toBe(opens + 1);
  });

  test('[P1] an error sent mid-stream is the message shown when retries run out', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');
    // Reconnects reach the backend but get no snapshot, only the error again.
    await page.evaluate(() => {
      (window as unknown as { fakeStream: FakeStream }).fakeStream.current = null;
    });

    for (const delay of [2_000, 4_000, 8_000]) {
      await live.fail('Redis went away.');
      await expect(page.getByText('Live updates dropped. Reconnecting…')).toBeVisible();
      await page.clock.runFor(delay);
      await expect.poll(async () => (await live.state()).open).toBe(1);
    }
    await live.fail('Redis went away.');
    await expect(runAlert(page)).toHaveText('Redis went away.');
  });

  test('[P1] a drop before the final run status still reconnects and shows why it ended', async ({ page }) => {
    const statuses = { main: 'completed', 'api-worker': 'failed', 'docs-worker': 'cancelled' } as const;
    const live = await startRun(page, view(statuses, 'executing'));
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'failed');

    await live.drop();
    await page.clock.runFor(2_000);
    await expect.poll(async () => (await live.state()).open).toBe(1);
    await live.send({ ...view(statuses, 'failed'), error: 'Interrupted by a backend restart' }, { end: true });

    await expect(page.getByText('Interrupted by a backend restart')).toBeVisible();
  });

  test('[P1] a hidden tab disconnects and catches up when shown again', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');

    await live.setTabHidden(true);
    await expect.poll(async () => (await live.state()).open).toBe(0);
    const { opens } = await live.state();
    await page.clock.runFor(60_000);
    expect((await live.state()).opens).toBe(opens);
    await expect(runAlert(page)).toHaveCount(0);

    await live.send(allDone);
    await live.setTabHidden(false);
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'completed');
  });

  test('[P1] the summary skips code fences and keeps a leading minus', async ({ page }) => {
    await startRun(
      page,
      view({ main: 'completed', 'docs-worker': 'completed' }, 'executing', {
        main: { result: '```json\nRoutes found\n```' },
        'docs-worker': { result: '-5 degrees' },
      }),
    );

    await expect(summary(page, 'main')).toHaveText('Routes found');
    await expect(summary(page, 'docs-worker')).toHaveText('-5 degrees');
  });

  test('[P1] after retries run out, Try again reconnects', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');

    await live.setFailing(true);
    await live.drop();
    const alert = runAlert(page);
    const { opens } = await live.state();
    for (const [index, delay] of [2_000, 4_000, 8_000].entries()) {
      await expect(page.getByText('Live updates dropped. Reconnecting…')).toBeVisible();
      await expect(alert).toHaveCount(0);
      await page.clock.runFor(delay);
      await expect.poll(async () => (await live.state()).opens).toBe(opens + index + 1);
    }
    await expect(alert).toHaveText('Run storage (Redis) is not reachable.');
    await expect(page.getByText('This list may be out of date', { exact: false })).toBeVisible();
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');

    await live.setFailing(false);
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect.poll(async () => (await live.state()).open).toBe(1);
    await live.send(allDone, { end: true });
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'completed');
    await expect(alert).toHaveCount(0);
  });

  test('[P0] closing and a new intent are blocked while the run is starting', async ({ page }) => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    await startRun(page, view({}, 'executing'), {
      expectRunView: false,
      onStart: async (route) => {
        await held;
        await route.fulfill(json({ run_id: 'run-1' }));
      },
    });
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('button', { name: 'Starting…' })).toBeVisible();

    await log.step('Escape, the close button, and the backdrop do nothing');
    await page.keyboard.press('Escape');
    // aria-disabled, so force past Playwright's enabled check to prove the click is ignored.
    await dialog.getByRole('button', { name: 'Close access review' }).click({ force: true });
    await page.mouse.click(5, 5);
    await expect(dialog).toBeVisible();
    await expect(page.getByRole('button', { name: 'Decompose task' })).toBeDisabled();

    await log.step('The run still shows once the start answers');
    release();
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Decompose task' })).toBeEnabled();
  });

  test('[P1] a run interrupted by a backend restart shows why', async ({ page }) => {
    const message = 'Interrupted by a backend restart';
    const live = await startRun(
      page,
      {
        ...view({ main: 'completed', 'api-worker': 'failed' }, 'failed', { 'api-worker': { error: message } }),
        finished_at: '2026-12-15T10:00:09Z',
        error: message,
      },
      { end: true },
    );

    await expect(page.getByRole('region', { name: 'Run' }).getByText(message).first()).toBeVisible();
    await expect(page.getByText('Run finished: 1 completed, 1 failed, 0 cancelled.')).toBeVisible();
    const { opens } = await live.state();
    await page.clock.runFor(60_000);
    await expect(row(page, 'docs-worker')).toHaveAttribute('data-status', 'planned');
    expect((await live.state()).opens).toBe(opens);
  });
});
