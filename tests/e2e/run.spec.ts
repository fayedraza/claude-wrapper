import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';

// Story 3.1b: Approve & Run starts the run and the page polls a simple
// status list. Every backend call is mocked with page.route(): no real
// Claude call and no Redis are involved.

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

type Status = 'executing' | 'completed' | 'failed' | 'cancelled' | null;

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

/** Mocks decompose, checklist (no items), and run start. GET /api/runs/run-1
 * returns `views[control.stage]`, so the test decides when the run moves on.
 * The page clock is faked, so polling advances only via `page.clock.runFor`. */
interface StartOptions {
  /** Custom POST /api/runs handler (e.g. to hold the start open). */
  onStart?: (route: Route) => Promise<void>;
  /** Wait for the run view after clicking Approve & Run (default true). */
  expectRunView?: boolean;
}

async function startRun(page: Page, views: unknown[], options: StartOptions = {}) {
  const counter = { gets: 0, stage: 0, failing: false };
  await page.clock.install();
  await page.route('**/api/meta-planner/decompose', (route: Route) => route.fulfill(json(plan)));
  await page.route('**/api/preflight/checklist', (route: Route) =>
    route.fulfill(json({ agents: plan.agents.map((a) => ({ agent_id: a.node_id, items: [] })) })),
  );
  await page.route('**/api/runs', (route: Route) =>
    options.onStart ? options.onStart(route) : route.fulfill(json({ run_id: 'run-1' })),
  );
  await page.route('**/api/runs/run-1', (route: Route) => {
    if (counter.failing) {
      counter.gets += 1;
      return route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'runs.store_unavailable', message: 'Run storage (Redis) is not reachable.', node_id: null }),
      });
    }
    const next = views[Math.min(counter.stage, views.length - 1)];
    counter.gets += 1;
    return route.fulfill(json(next));
  });

  await page.goto('/');
  await page.getByLabel('Describe the task you want to get done').fill('add OAuth2 login');
  await page.getByRole('button', { name: 'Decompose task' }).click();
  await page.getByRole('button', { name: 'Review access', exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Approve & Run' }).click();
  if (options.expectRunView !== false) {
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeVisible();
  }
  return counter;
}

const row = (page: Page, id: string) => page.getByTestId(`run-agent-${id}`);
// Scoped to the run view: Next.js has its own (empty) route-announcer alert.
const runAlert = (page: Page) => page.getByRole('region', { name: 'Run' }).getByRole('alert');

// Tests that deliberately return 5xx opt out of the network-error monitor.
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

test.describe('Run status list', () => {
  test('[P0] agents progress from planned to executing to completed, then polling stops', async ({ page }) => {
    const counter = await startRun(page, [
      view({}, 'executing'),
      view({ main: 'executing', 'docs-worker': 'executing' }, 'executing'),
      view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed'),
    ]);

    await log.step('Planned first');
    await expect(page.getByText('claude-sonnet-5-5')).toBeVisible();
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'planned');
    await expect(row(page, 'main').getByText('planned', { exact: true })).toBeVisible();

    await log.step('Then executing');
    counter.stage = 1;
    await page.clock.runFor(2_000);
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');
    await expect(row(page, 'main').getByText('executing', { exact: true })).toBeVisible();
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'planned');

    await log.step('Then completed, with each result shown');
    counter.stage = 2;
    await page.clock.runFor(2_000);
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'completed');
    await expect(row(page, 'api-worker').getByText('api-worker finished its part')).toBeVisible();
    await expect(row(page, 'main').getByText('1,500 tokens')).toBeVisible();
    await expect(page.getByText('Run finished: 3 completed, 0 failed, 0 cancelled.')).toBeVisible();

    await log.step('No more polling once every agent is terminal');
    const getsAtFinish = counter.gets;
    await page.clock.runFor(10_000);
    await expect(page.getByText('Run finished', { exact: false })).toBeVisible();
    expect(counter.gets).toBe(getsAtFinish);
  });

  test('[P0] a failed agent shows its message and its dependent is cancelled', async ({ page }) => {
    await startRun(page, [
      view(
        { main: 'failed', 'api-worker': 'cancelled', 'docs-worker': 'completed' },
        'failed',
        {
          main: { error: 'Connection error.' },
          'api-worker': { error: 'Not run because a dependency did not complete.' },
        },
      ),
    ]);

    await expect(row(page, 'main')).toHaveAttribute('data-status', 'failed');
    await expect(row(page, 'main').getByText('failed', { exact: true })).toBeVisible();
    await expect(row(page, 'main').getByText('Connection error.')).toBeVisible();
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'cancelled');
    await expect(row(page, 'api-worker').getByText('Not run because a dependency did not complete.')).toBeVisible();
    await expect(row(page, 'docs-worker')).toHaveAttribute('data-status', 'completed');
    await expect(page.getByText('Run finished: 1 completed, 1 failed, 1 cancelled.')).toBeVisible();
  });

  test('[P1] a new intent stops polling the old run', async ({ page }) => {
    const counter = await startRun(page, [view({ main: 'executing' }, 'executing')]);
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');

    await page.getByRole('button', { name: 'Decompose task' }).click();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toHaveCount(0);
    const getsAfterReset = counter.gets;
    await page.clock.runFor(10_000);
    await expect(page.getByRole('button', { name: 'Review access', exact: true })).toBeVisible();
    expect(counter.gets).toBe(getsAfterReset);
  });

  test('[P1] a failed poll retries automatically and the rows update', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const counter = await startRun(page, [view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed')], {
      expectRunView: false,
    });
    // Fail from the very first poll.
    counter.failing = true;
    await page.clock.runFor(2_000);
    await expect(page.getByText('Could not reach the backend. Retrying…')).toBeVisible();
    await expect(page.getByText('This list updates every 2 seconds')).toHaveCount(0);

    counter.failing = false;
    await page.clock.runFor(8_000);
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'completed');
    await expect(runAlert(page)).toHaveCount(0);
  });

  test('[P1] after retries run out, Try again resumes polling', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const counter = await startRun(page, [view({ main: 'executing' }, 'executing'), view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed')]);
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');

    counter.failing = true;
    const alert = runAlert(page);
    await expect(async () => {
      await page.clock.runFor(2_000);
      await expect(alert).toBeVisible({ timeout: 500 });
    }).toPass();
    await expect(alert).toHaveText('Run storage (Redis) is not reachable.');
    await expect(page.getByText('Updates paused', { exact: false })).toBeVisible();

    counter.failing = false;
    counter.stage = 1;
    await page.getByRole('button', { name: 'Try again' }).click();
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'completed');
    await expect(alert).toHaveCount(0);
  });

  test('[P1] a terminal run with an agent never started stops polling', async ({ page }) => {
    const finishedEarly = { ...view({ main: 'failed' }, 'failed', { main: { error: 'The run stopped unexpectedly' } }), finished_at: '2026-12-15T10:00:04Z' };
    const counter = await startRun(page, [finishedEarly]);

    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'planned');
    await expect(page.getByText('Run finished', { exact: false })).toBeVisible();
    const gets = counter.gets;
    await page.clock.runFor(10_000);
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'failed');
    expect(counter.gets).toBe(gets);
  });

  test('[P0] closing and a new intent are blocked while the run is starting', async ({ page }) => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    await startRun(page, [view({}, 'executing')], {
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

  test('[P1] a run interrupted by a backend restart shows why and stops polling', async ({ page }) => {
    const interrupted = {
      ...view(
        { main: 'completed', 'api-worker': 'failed', 'docs-worker': 'cancelled' },
        'failed',
        {
          'api-worker': { error: 'Interrupted by a backend restart' },
          'docs-worker': { error: 'Interrupted by a backend restart' },
        },
      ),
      finished_at: '2026-12-15T10:00:09Z',
      error: 'Interrupted by a backend restart',
    };
    const counter = await startRun(page, [interrupted]);

    await expect(page.getByRole('region', { name: 'Run' }).getByText('Interrupted by a backend restart').first()).toBeVisible();
    await expect(page.getByText('Run finished: 1 completed, 1 failed, 1 cancelled.')).toBeVisible();
    const gets = counter.gets;
    await page.clock.runFor(10_000);
    await expect(row(page, 'docs-worker')).toHaveAttribute('data-status', 'cancelled');
    expect(counter.gets).toBe(gets);
  });
});
