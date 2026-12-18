import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';
import { startRun, view, type Status } from '../support/live-run';

// Story 3.4: an agent's flight path, live. The agent reports each context
// node it starts working from; the details show the current node, the ones
// passed, and the ones entered off the planned path. Pushed through the same
// fake live stream as the other run specs: no real Claude call, no Redis.

const pathNodes = ['n1', 'n2', 'n3', 'extra'].map((id, i) => ({
  node_id: id,
  topic: id === 'extra' ? 'Extra notes' : `Topic ${i + 1}`,
  source: 'claude_context',
  source_ref: null,
  neighbors: [],
  required: true,
  status: null,
  telemetry: null,
  live_stream: null,
  checkpoint_ref: null,
}));

const entered = (...ids: string[]) => ids.map((node_id, i) => ({ node_id, at: `2026-12-15T10:00:0${i}Z` }));

function runWith(status: Status, ids: string[], current: string | null = ids.at(-1) ?? null, runStatus = 'executing') {
  return view({ main: status }, runStatus, {
    main: { nodes: pathNodes, flight_path: ['n1', 'n2', 'n3'], entered_nodes: entered(...ids), current_node: current },
  });
}

const contextNode = (page: Page, id: string) =>
  page.getByTestId('run-agent-main').locator(`[data-testid="context-node"][data-node-id="${id}"]`);

async function expectStates(page: Page, states: Record<string, string>) {
  for (const [id, state] of Object.entries(states)) {
    await expect(contextNode(page, id)).toHaveAttribute('data-state', state);
  }
}

async function openDetails(page: Page) {
  await page.getByRole('button', { name: 'Show details of main' }).click();
}

test.describe('Live flight path', () => {
  test('[P0] the current node moves as the agent reports, without the view jumping', async ({ page }) => {
    const live = await startRun(page, runWith('executing', []));
    await openDetails(page);
    const main = page.getByTestId('run-agent-main');

    await log.step('Nothing reported yet: the plan, numbered');
    await expect(main.getByText("This agent hasn't reported a context node yet.")).toBeVisible();
    await expectStates(page, { n1: 'upcoming', n2: 'upcoming', n3: 'upcoming' });
    await expect(contextNode(page, 'n2').getByLabel('Flight path position 2')).toBeVisible();

    await log.step('First node');
    await live.send(runWith('executing', ['n1']));
    await expectStates(page, { n1: 'current', n2: 'upcoming' });
    await expect(contextNode(page, 'n1').getByText('Working from this now')).toBeVisible();
    await expect(contextNode(page, 'n1')).toHaveAttribute('aria-current', 'step');
    await expect(main.getByTestId('flight-announcement')).toHaveText('Now working from Topic 1');

    await log.step('Second node: the first is passed');
    // Once drawn, nothing on the page moves.
    await expect(main.getByTestId('context-graph').getByTestId('context-plane')).toBeVisible();
    const before = await contextNode(page, 'n3').boundingBox();
    await live.send(runWith('executing', ['n1', 'n2']));
    await expectStates(page, { n1: 'passed', n2: 'current', n3: 'upcoming' });
    await expect(contextNode(page, 'n1').getByText('Passed')).toBeVisible();
    await expect(main.getByTestId('flight-announcement')).toHaveText('Now working from Topic 2');
    await expect(main.getByText('Path taken: Topic 1 → Topic 2')).toBeVisible();
    expect((await contextNode(page, 'n3').boundingBox())?.y).toBe(before?.y);

    await log.step('Completed: every entered node is passed, the rest not reported');
    await live.send(runWith('completed', ['n1', 'n2'], null, 'completed'), { end: true });
    await expectStates(page, { n1: 'passed', n2: 'passed', n3: 'not_reported' });
    await expect(contextNode(page, 'n3').getByText('Not reported')).toBeVisible();
    await expect(main.getByTestId('flight-announcement')).toHaveText('');
  });

  test('[P0] nodes entered off the plan, or out of order, are shown as entered', async ({ page }) => {
    await startRun(page, runWith('executing', ['n2', 'extra', 'n1']));
    await openDetails(page);

    await expectStates(page, { n2: 'passed', extra: 'passed', n1: 'current', n3: 'upcoming' });
    await expect(contextNode(page, 'extra').getByText('Entered off the planned path')).toBeVisible();
    await expect(contextNode(page, 'n1').getByTestId('node-off-path')).toHaveCount(0);
    await expect(
      page.getByTestId('run-agent-main').getByText('Path taken: Topic 2 → Extra notes → Topic 1. Not the planned order.'),
    ).toBeVisible();
  });

  test('[P0] a stopped agent shows where it stopped', async ({ page }) => {
    await startRun(page, runWith('cancelled', ['n1', 'n2'], 'n2', 'cancelled'), { end: true });
    await openDetails(page);

    await expectStates(page, { n1: 'passed', n2: 'stopped', n3: 'not_reported' });
    await expect(contextNode(page, 'n2').getByText('Stopped here')).toBeVisible();
  });

  test('[P0] an agent that never reported shows only the plan', async ({ page }) => {
    await startRun(page, runWith('completed', [], null, 'completed'), { end: true });
    await openDetails(page);

    await expect(
      page.getByText("This agent didn't report which context nodes it worked from, so only the plan is shown."),
    ).toBeVisible();
    await expect(page.getByTestId('run-agent-main').getByText('Passed')).toHaveCount(0);
  });

  for (const status of ['executing', 'completed', 'failed', 'cancelled'] as const) {
    test(`[P0] a run from before flight paths shows only its plan (${status})`, async ({ page }) => {
      const runStatus = status === 'executing' ? 'executing' : status;
      await startRun(page, view({ main: status }, runStatus), { end: status !== 'executing' });
      await openDetails(page);

      await expect(page.getByTestId('context-node').getByText('Auth module')).toBeVisible();
      await expect(page.getByTestId('flight-progress')).toHaveCount(0);
      await expect(page.getByText(/reported a context node|didn't report/)).toHaveCount(0);
      await expect(page.getByTestId('node-state')).toHaveCount(0);
      await expect(page.getByLabel(/Flight path position/)).toHaveCount(0);
    });
  }

  test('[P0] a failed agent shows where it was', async ({ page }) => {
    await startRun(page, runWith('failed', ['n1', 'n2'], 'n2', 'failed'), { end: true });
    await openDetails(page);

    await expectStates(page, { n1: 'passed', n2: 'stopped', n3: 'not_reported' });
    await expect(contextNode(page, 'n2').getByText('Stopped here')).toBeVisible();
    await expect(page.getByTestId('run-agent-main').getByTestId('flight-announcement')).toHaveText('');
  });

  test('[P0] an agent cancelled before it started shows only the plan', async ({ page }) => {
    const run = view({ main: 'cancelled' }, 'cancelled', {
      main: {
        nodes: pathNodes,
        flight_path: ['n1', 'n2', 'n3'],
        entered_nodes: [],
        current_node: null,
        started_at: null,
        error: 'Not run because a dependency did not complete.',
      },
    });
    await startRun(page, run, { end: true });
    await openDetails(page);

    await expectStates(page, { n1: 'planned', n2: 'planned', n3: 'planned' });
    await expect(page.getByTestId('flight-progress')).toHaveCount(0);
    await expect(contextNode(page, 'n2').getByLabel('Flight path position 2')).toBeVisible();
  });

  test('[P1] a current node the agent was not given is never shown or announced', async ({ page }) => {
    await startRun(page, runWith('executing', [], 'nope'));
    await openDetails(page);

    await expectStates(page, { n1: 'upcoming', n2: 'upcoming', n3: 'upcoming' });
    await expect(page.getByTestId('run-agent-main').getByTestId('flight-announcement')).toHaveText('');
  });

  test('[P0] a refresh mid-run shows the same current and passed nodes', async ({ page }) => {
    const run = runWith('executing', ['n1', 'n2']);
    await page.route('**/api/runs/run-1/events', (route: Route) =>
      route.fulfill({ status: 200, contentType: 'text/event-stream', body: `event: run\ndata: ${JSON.stringify(run)}\n\n` }),
    );
    await page.goto('/?run=run-1');
    await openDetails(page);
    await expectStates(page, { n1: 'passed', n2: 'current', n3: 'upcoming' });

    await page.reload();
    await openDetails(page);
    await expectStates(page, { n1: 'passed', n2: 'current', n3: 'upcoming' });
  });

  test('[P1] canvas details show the path; the cards and arrows do not', async ({ page }) => {
    await startRun(page, runWith('executing', ['n1']));
    await page.getByRole('button', { name: 'canvas', exact: true }).click();
    await page.getByRole('button', { name: /^main,/ }).click();

    const details = page.getByRole('list', { name: 'Selected agent' });
    await expect(details.locator('[data-node-id="n1"]')).toHaveAttribute('data-state', 'current');
    await expect(page.getByTestId('card-main').getByText('Working from this now')).toHaveCount(0);
  });

  test('[P1] no movement under reduced motion', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await startRun(page, runWith('executing', ['n1']));
    await openDetails(page);

    const dot = contextNode(page, 'n1').locator('[aria-hidden="true"]');
    await expect(dot).toBeVisible();
    expect(await dot.evaluate((el) => getComputedStyle(el).animationName)).toBe('none');
  });
});
