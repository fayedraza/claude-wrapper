import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';

// Story 3.10: reopen and resume runs. Every backend call is mocked; all runs
// here are finished, so each live stream is one complete message.

const json = (body: unknown, status = 200) => ({ status, contentType: 'application/json', body: JSON.stringify(body) });
const problem = (error_code: string, message: string, status: number) => json({ error_code, message, node_id: null }, status);
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

function runAgent(agent_id: string, status: string, extra = {}) {
  const done = status === 'completed';
  return {
    agent_id, responsibility: `${agent_id} work`, depends_on: [], nodes: [], status,
    result: done ? `${agent_id} finished its part` : null, error: done ? null : 'It broke.',
    input_tokens: null, output_tokens: null, started_at: null, finished_at: null, ...extra,
  };
}

const oldRun = {
  run_id: 'old', plan_id: 'p', intent: 'add OAuth2 login', model: 'm', model_source: null, status: 'failed',
  created_at: '2026-12-15T10:00:00Z', finished_at: '2026-12-15T10:05:00Z', can_resume: true,
  agents: [runAgent('main', 'completed'), runAgent('api-worker', 'failed', { input_tokens: 400, output_tokens: 600, tokens_estimated: true })],
};
const newRun = {
  ...oldRun, run_id: 'new', status: 'completed', can_resume: false, resumed_from: 'old',
  agents: [runAgent('main', 'completed', { kept_from: 'old' }), runAgent('api-worker', 'completed')],
};
const summaries = [
  { run_id: 'old', readable: true, intent: 'add OAuth2 login', status: 'failed', created_at: '2026-12-15T10:00:00Z', agent_count: 2, completed_count: 1 },
  { run_id: 'x', readable: false, intent: '', status: null, created_at: null, agent_count: 0, completed_count: 0 },
];
const runList = () => ({ runs: summaries, store_error: null });
const resumeAgents = (rerunMain: boolean, changed: string[] = []) => ({
  run_id: 'old',
  agents: [
    { agent_id: 'main', runs: rerunMain, reason: rerunMain ? 'You chose to run it again' : null, completed: true, changed_files: changed, changes_unknown: false },
    { agent_id: 'api-worker', runs: true, reason: 'It failed', completed: false, changed_files: [], changes_unknown: false },
  ],
});
const planAgent = {
  node_id: 'api-worker', parent_id: 'main', responsibility: 'api work', depends_on: ['main'], nodes: [], flight_path: [],
  estimated_tokens: 1, estimated_duration_seconds: 1, estimated_cost_usd: 0.01,
};
const resumePlan = {
  plan_id: 'resume-plan', intent: 'add OAuth2 login', agents: [planAgent],
  aggregate_estimated_tokens: 1, aggregate_estimated_duration_seconds: 1, aggregate_estimated_cost_usd: 0.01,
};

async function mockRuns(page: Page, runs: Record<string, unknown>) {
  const opens: string[] = [];
  await page.route('**/api/runs/*/events', (route: Route) => {
    const id = new URL(route.request().url()).pathname.split('/')[3];
    opens.push(id);
    if (!(id in runs)) return route.fulfill(problem('runs.not_found', 'Run was not found.', 404));
    return route.fulfill({ status: 200, contentType: 'text/event-stream', body: `event: run\ndata: ${JSON.stringify(runs[id])}\n\n` });
  });
  return opens;
}

const row = (page: Page, id: string) => page.getByTestId(`run-agent-${id}`);

test.describe('Reopen a run', () => {
  test('[P0] a run opens from its address and survives a refresh', async ({ page }) => {
    await mockRuns(page, { old: oldRun });

    await page.goto('/?run=old');
    await expect(page.getByRole('region', { name: 'Run', exact: true }).getByText('add OAuth2 login')).toBeVisible();
    await expect(row(page, 'api-worker').getByText('Tokens: at least 1k (in 400 · out at least 600) · No estimate')).toBeVisible();

    await page.reload();
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'completed');
  });

  test('[P0] the Runs list opens a run by keyboard, and Back returns', async ({ page }) => {
    await mockRuns(page, { old: oldRun });
    await page.route('**/api/runs', (route: Route) => route.fulfill(json(runList())));
    await page.goto('/');

    await page.getByRole('button', { name: 'Runs', exact: true }).focus();
    await page.keyboard.press('Enter');
    const drawer = page.getByRole('dialog', { name: 'Runs' });
    const item = drawer.getByRole('link', { name: /add OAuth2 login/ });
    await expect(item).toContainText('failed');
    await expect(item).toContainText('1 of 2 agents completed');
    await expect(drawer.getByText("This run's stored data can't be read.")).toBeVisible();

    await item.focus();
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/\?run=old$/);
    await expect(drawer).toHaveCount(0);
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeFocused();

    await log.step('Choosing the run already open just closes the list');
    await page.getByRole('button', { name: 'Runs', exact: true }).click();
    await item.click();
    await expect(drawer).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Runs', exact: true })).toBeFocused();

    await page.goBack();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toHaveCount(0);
  });

  test('[P1] Escape closes the Runs list and returns focus', async ({ page }) => {
    await page.route('**/api/runs', (route: Route) => route.fulfill(json({ runs: [], store_error: null })));
    await page.goto('/');
    await page.getByRole('button', { name: 'Runs', exact: true }).click();
    await expect(page.getByText('No runs yet.', { exact: false })).toBeVisible();

    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Runs', exact: true })).toBeFocused();
  });

  test('[P1] a missing run says so without retrying, and leads back', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await page.clock.install();
    const opens = await mockRuns(page, {});
    await page.goto('/?run=gone');

    await expect(page.getByText('This run is no longer stored', { exact: false })).toBeVisible();
    const before = opens.length;
    await page.clock.runFor(60_000);
    await expect(page.getByText('This run is no longer stored', { exact: false })).toBeVisible();
    expect(opens.length).toBe(before);

    await page.getByRole('link', { name: 'Start a new task' }).click();
    await expect(page).toHaveURL(/\/$/);
    await expect(page.getByLabel('Describe the task you want to get done')).toBeFocused();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toHaveCount(0);
  });

  test('[P1] a list that fails to load can be tried again', SKIP_NETWORK_MONITORING, async ({ page }) => {
    let failing = true;
    await page.route('**/api/runs', (route: Route) =>
      route.fulfill(failing ? problem('runs.store_unavailable', 'Redis is not reachable.', 503) : json(runList())),
    );
    await page.goto('/');
    await page.getByRole('button', { name: 'Runs', exact: true }).click();
    const drawer = page.getByRole('dialog', { name: 'Runs' });
    await expect(drawer.getByRole('alert')).toHaveText('Redis is not reachable.');

    failing = false;
    await drawer.getByRole('button', { name: 'Try again' }).click();
    await expect(drawer.getByRole('link', { name: /add OAuth2 login/ })).toBeVisible();
  });
});

test.describe('Resume a run', () => {
  async function openResume(page: Page, changed: string[]) {
    await mockRuns(page, { old: oldRun, new: newRun });
    await page.route(/\/api\/runs\/old\/resume(\?.*)?$/, (route: Route) => {
      if (route.request().method() === 'POST') return route.fulfill(json(resumePlan));
      const rerun = new URL(route.request().url()).searchParams.getAll('rerun');
      return route.fulfill(json(resumeAgents(rerun.includes('main'), changed)));
    });
    await page.route('**/api/preflight/checklist', (route: Route) =>
      route.fulfill(json({ agents: [{ agent_id: 'api-worker', items: [] }] })),
    );
    await page.goto('/?run=old');
    await page.getByRole('button', { name: 'Resume run' }).click();
    return page.getByRole('region', { name: 'Resume run' });
  }

  test('[P0] resume shows what is kept, asks for access, and opens the new run', async ({ page }) => {
    const panel = await openResume(page, []);
    const starts: unknown[] = [];
    await page.route('**/api/runs', (route: Route) => {
      starts.push(route.request().postDataJSON());
      return route.fulfill(json({ run_id: 'new' }));
    });

    await expect(panel.getByText('1 of 2 agents will run')).toBeVisible();
    await expect(panel.getByRole('listitem')).toHaveText('api-worker — It failed');
    await expect(panel.getByText('Kept, at no extra cost')).toBeVisible();
    await expect(panel.getByRole('checkbox')).toHaveCount(0);

    await panel.getByRole('button', { name: 'Review access' }).click();
    await page.getByRole('dialog').getByRole('button', { name: 'Approve & Run' }).click();

    await expect(page).toHaveURL(/\?run=new$/);
    await expect(row(page, 'main').getByText('Reused — no new tokens')).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeFocused();
    expect(starts).toEqual([{ plan_id: 'resume-plan', decisions: [] }]);

    await log.step('The new run links back');
    await page.getByRole('link', { name: 'an earlier run' }).click();
    await expect(page).toHaveURL(/\?run=old$/);
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeFocused();
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'failed');
  });

  test('[P0] an agent whose file changed can be ticked to run again', async ({ page }) => {
    const panel = await openResume(page, ['backend/auth.py']);

    await expect(panel.getByText('backend/auth.py')).toBeVisible();
    const box = panel.getByRole('checkbox', { name: /Run main again/ });
    await expect(box).not.toBeChecked();
    await box.focus();
    await page.keyboard.press('Space');
    await expect(panel.getByText('2 of 2 agents will run')).toBeVisible();
    await expect(box).toBeChecked();

    const request = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith('/old/resume'));
    await panel.getByRole('button', { name: 'Review access' }).click();
    expect((await request).postDataJSON()).toEqual({ rerun: ['main'] });
  });

  test('[P1] a run already continued links to the newer one', async ({ page }) => {
    await mockRuns(page, { old: { ...oldRun, can_resume: false, resumed_by: 'new' }, new: newRun });
    await page.goto('/?run=old');

    await expect(page.getByRole('button', { name: 'Resume run' })).toHaveCount(0);
    await page.getByRole('link', { name: 'a newer run' }).click();
    await expect(page).toHaveURL(/\?run=new$/);
  });

  test('[P1] a run whose plan is gone explains why it cannot resume', async ({ page }) => {
    const note = "This run can't be resumed, because the plan it was made from is no longer stored.";
    await mockRuns(page, { old: { ...oldRun, can_resume: false, resume_note: note } });
    await page.goto('/?run=old');

    await expect(page.getByText(note)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Resume run' })).toHaveCount(0);
  });

  test('[P1] a failure while preparing is shown and can be tried again', SKIP_NETWORK_MONITORING, async ({ page }) => {
    let failing = true;
    await mockRuns(page, { old: oldRun });
    await page.route('**/api/runs/old/resume', (route: Route) =>
      route.fulfill(failing ? problem('runs.store_unavailable', 'Redis is not reachable.', 503) : json(resumeAgents(false))),
    );
    await page.goto('/?run=old');
    await page.getByRole('button', { name: 'Resume run' }).click();
    const panel = page.getByRole('region', { name: 'Resume run' });
    await expect(panel.getByRole('alert')).toHaveText('Redis is not reachable.');

    failing = false;
    await panel.getByRole('button', { name: 'Try again' }).click();
    await expect(panel.getByText('1 of 2 agents will run')).toBeVisible();
    await expect(panel.getByRole('alert')).toHaveCount(0);
  });

  test('[P1] a tab left on a run continued elsewhere catches up', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const runs: Record<string, unknown> = { old: oldRun, new: newRun };
    await mockRuns(page, runs);
    await page.route('**/api/runs/old/resume', (route: Route) => {
      runs.old = { ...oldRun, can_resume: false, resumed_by: 'new' };
      return route.fulfill(problem('runs.not_resumable', 'This run was already continued in a newer run.', 409));
    });
    await page.goto('/?run=old');
    await page.getByRole('button', { name: 'Resume run' }).click();

    await expect(page.getByRole('link', { name: 'a newer run' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Resume run' })).toHaveCount(0);
  });

  test('[P1] a plan that arrives after leaving does not open a review', async ({ page }) => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    await page.goto('/');
    await mockRuns(page, { old: oldRun });
    await page.route('**/api/runs', (route: Route) => route.fulfill(json(runList())));
    await page.route('**/api/runs/old/resume', async (route: Route) => {
      if (route.request().method() === 'GET') return route.fulfill(json(resumeAgents(false)));
      await held;
      return route.fulfill(json(resumePlan)).catch(() => {}); // the page gave up on it
    });
    await page.getByRole('button', { name: 'Runs', exact: true }).click();
    await page.getByRole('link', { name: /add OAuth2 login/ }).click();
    await page.getByRole('button', { name: 'Resume run' }).click();
    const gaveUp = page.waitForEvent('requestfailed', (r) => r.method() === 'POST');
    await page.getByRole('button', { name: 'Review access' }).click();
    await expect(page.getByRole('button', { name: 'Preparing…' })).toBeVisible();

    await page.goBack();
    await gaveUp;
    release();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toHaveCount(0);
    await expect(page.getByRole('dialog')).toHaveCount(0);
  });

  test('[P1] closing the review returns focus, and Back closes it', async ({ page }) => {
    await page.goto('/');
    const panel = await openResume(page, []);
    await panel.getByRole('button', { name: 'Review access' }).focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('dialog')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(panel.getByRole('button', { name: 'Review access' })).toBeFocused();

    await page.keyboard.press('Enter');
    await expect(page.getByRole('dialog')).toBeVisible();
    await page.goBack();
    await expect(page.getByRole('dialog')).toHaveCount(0);
  });

  test('[P1] resuming a run keeps a plan that was waiting for review', async ({ page }) => {
    await mockRuns(page, { old: oldRun, new: newRun });
    await page.route('**/api/meta-planner/decompose', (route: Route) =>
      route.fulfill(json({ ...resumePlan, plan_id: 'waiting-plan', agents: [{ ...planAgent, node_id: 'waiting-agent' }] })),
    );
    await page.route('**/api/runs', (route: Route) =>
      route.fulfill(json(route.request().method() === 'POST' ? { run_id: 'new' } : runList())),
    );
    await page.route('**/api/runs/old/resume', (route: Route) =>
      route.fulfill(json(route.request().method() === 'POST' ? resumePlan : resumeAgents(false))),
    );
    await page.route('**/api/preflight/checklist', (route: Route) => route.fulfill(json({ agents: [] })));
    await page.goto('/');
    await page.getByLabel('Describe the task you want to get done').fill('something else');
    await page.getByRole('button', { name: 'Decompose task' }).click();
    await expect(page.getByText('waiting-agent').first()).toBeVisible();

    await page.getByRole('button', { name: 'Runs', exact: true }).click();
    await page.getByRole('link', { name: /add OAuth2 login/ }).click();
    await page.getByRole('button', { name: 'Resume run' }).click();
    await page.getByRole('button', { name: 'Review access' }).click();
    await page.getByRole('dialog').getByRole('button', { name: 'Approve & Run' }).click();
    await expect(page).toHaveURL(/\?run=new$/);

    await page.goBack();
    await page.goBack();
    await expect(page.getByText('waiting-agent').first()).toBeVisible();
  });
});
