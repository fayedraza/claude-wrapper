import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';
import { activeCall, json, mcpNode, startRun, toolCall, view } from '../support/live-run';

// Stories 3.1b and 3.2: Approve & Run starts the run and the page follows it
// live. Ordinary backend calls are mocked with page.route(); the live update
// stream is a fake the test pushes to, because page.route() can only answer
// with a complete body. No real Claude call and no Redis are involved.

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
    await expect(row(page, 'main').getByText('Tokens: 1.5k (in 1.2k · out 300) · estimated 500')).toBeVisible();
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

  test('[P0] the result opens on demand, by keyboard', async ({ page }) => {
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

    await log.step('An update keeps an open result open');
    await live.send(view({ main: 'completed', 'api-worker': 'completed' }, 'executing', {
      main: { result: '## **Plan** ready\n\nSecond paragraph.' },
    }));
    await expect(row(page, 'api-worker')).toHaveAttribute('data-status', 'completed');
    await expect(page.getByText('Second paragraph.')).toBeVisible();
  });

  test('[P0] the list shows each agent type and, on demand, its task and files', async ({ page }) => {
    await startRun(page, view({ main: 'completed', 'api-worker': 'failed' }, 'executing', {
      main: { task_type: 'plan' },
      'api-worker': { task_type: 'build', error: 'It broke.' },
    }));

    await expect(row(page, 'main').getByText('plan', { exact: true })).toBeVisible();
    await expect(row(page, 'api-worker').getByText('build', { exact: true })).toBeVisible();
    await expect(page.getByText('Task: main work')).toHaveCount(0);

    await page.getByRole('button', { name: 'Show details of main' }).focus();
    await page.keyboard.press('Enter');
    await expect(row(page, 'main').getByText('Task: main work')).toBeVisible();
    await expect(row(page, 'main').getByText('backend/auth.py')).toBeVisible();
    await page.getByRole('button', { name: 'Show details of api-worker' }).click();
    await expect(row(page, 'api-worker').getByText('Uses results from: main')).toBeVisible();
  });

  test('[P1] the details list the tool calls run, those refused, and server problems', async ({ page }) => {
    // Story 4.1b: recorded calls and problems, as plain text.
    const call = (tool: string, outcome: string, result: string, changes = false) => ({
      server: 'github',
      tool,
      can_make_changes: changes,
      input_summary: '{"query": "login"}',
      outcome,
      result_summary: result,
      duration_seconds: 1.5,
      at: '2026-12-21T10:00:00Z',
    });
    await startRun(
      page,
      view({ main: 'completed' }, 'executing', {
        main: {
          tool_calls: [
            call('search_issues', 'ok', 'found: login'),
            call('create_issue', 'cancelled', 'Stopped while it ran; it may have run.', true),
            call('search_issues', 'refused', 'Invalid input, so the tool wasn\'t run'),
          ],
          server_problems: ["Couldn't start jira: its command wasn't found"],
        },
      }),
    );

    await page.getByRole('button', { name: 'Show details of main' }).click();
    const problems = row(page, 'main').getByRole('list', { name: 'MCP server problems of main' });
    await expect(problems).toContainText("Couldn't start jira: its command wasn't found");
    const ran = row(page, 'main').getByRole('list', { name: 'Tool calls of main' });
    await expect(ran.getByRole('listitem')).toHaveCount(2);
    await expect(ran).toContainText('github/search_issues: ok, 1.5 s. Input: {"query": "login"}. Result: found: login');
    await expect(ran).toContainText('github/create_issue (can make changes): cancelled');
    const refused = row(page, 'main').getByRole('list', { name: 'Tool calls refused, not run of main' });
    await expect(refused.getByRole('listitem')).toHaveCount(1);
    await expect(refused).toContainText("Invalid input, so the tool wasn't run");
  });

  test('[P0] the row says which tool is being called, live, and counts the calls', async ({ page }) => {
    // Story 4.1c: visible without opening details; text, not colour.
    const tools = (id: string) => row(page, id).getByTestId('agent-tools');
    const start = '2026-12-21T10:00:00Z';
    const github = { nodes: [mcpNode('github')] };
    const live = await startRun(
      page,
      view({ main: 'executing' }, 'executing', {
        main: { ...github, active_tool_calls: [activeCall('github', 'search_issues', start)] },
      }),
      { clockTime: '2026-12-21T10:00:03Z' },
    );
    await expect(tools('main')).toHaveText('Calling github › search_issues… 3s');
    await page.clock.runFor(2000);
    await expect(tools('main')).toHaveText('Calling github › search_issues… 5s');
    // Nothing on rows with no tool activity.
    await expect(tools('docs-worker')).toHaveCount(0);

    await log.step('Two at once, the first able to make changes');
    await live.send(
      view({ main: 'executing' }, 'executing', {
        main: {
          ...github,
          active_tool_calls: [activeCall('github', 'create_issue', start, true), activeCall('github', 'search_issues', start)],
        },
      }),
    );
    await expect(tools('main')).toHaveText('Calling github › create_issue… 5s · can make changes · +1 more');

    await log.step('Ended: the count goes up; a refused call is counted apart');
    const calls = [toolCall('github', 'create_issue', 'ok'), toolCall('github', 'search_issues', 'ok'), toolCall('github', 'nope', 'refused')];
    await live.send(view({ main: 'executing' }, 'executing', { main: { ...github, tool_calls: calls } }));
    await expect(tools('main')).toHaveText('2 tool calls · 1 refused');

    await log.step('Paused: no "Calling…", the counts stay');
    await live.send(
      view({ main: 'waiting_input' }, 'executing', {
        main: { ...github, tool_calls: calls, question: 'Which one?', active_tool_calls: [activeCall('github', 'slow', start)] },
      }),
    );
    await expect(tools('main')).toHaveText('2 tool calls · 1 refused');

    await log.step('Stopped mid-call: the cancelled call counts; a server problem is counted');
    const stopped = [...calls, toolCall('github', 'slow', 'cancelled')];
    await live.send(
      view({ main: 'cancelled' }, 'cancelled', {
        main: { ...github, tool_calls: stopped, server_problems: ["Couldn't start jira: its command wasn't found"] },
      }),
      { end: true },
    );
    await expect(tools('main')).toHaveText('3 tool calls (1 cancelled) · 1 refused · 1 server problem');
    await expect(tools('main')).not.toContainText('Calling');
    // Never inputs or results on the row.
    await expect(row(page, 'main')).not.toContainText('found: login');
  });

  test('[P1] the row counts errors and cancelled calls, flags any change-making call, and times by the backend clock', async ({ page }) => {
    const tools = (id: string) => row(page, id).getByTestId('agent-tools');
    const github = { nodes: [mcpNode('github')] };
    // The browser's clock is 7 s behind the backend's: the timer follows the backend.
    const live = await startRun(
      page,
      view({ main: 'executing' }, 'executing', {
        main: {
          ...github,
          active_tool_calls: [
            activeCall('github', 'search_issues', '2026-12-21T10:00:00Z'),
            activeCall('github', 'create_issue', '2026-12-21T10:00:05Z', true),
          ],
        },
      }),
      { clockTime: '2026-12-21T10:00:03Z' },
    );
    await live.send({
      ...view({ main: 'executing' }, 'executing', {
        main: {
          ...github,
          active_tool_calls: [
            activeCall('github', 'search_issues', '2026-12-21T10:00:00Z'),
            activeCall('github', 'create_issue', '2026-12-21T10:00:05Z', true),
          ],
          tool_calls: [
            toolCall('github', 'a', 'ok'),
            toolCall('github', 'b', 'error'),
            toolCall('github', 'c', 'error'),
            toolCall('github', 'd', 'cancelled'),
          ],
        },
      }),
      server_time: '2026-12-21T10:00:10Z',
    });
    await expect(tools('main')).toHaveText(
      'Calling github › search_issues… 10s · can make changes · +1 more · 4 tool calls (2 errors, 1 cancelled)',
    );
    await page.clock.runFor(2000);
    await expect(tools('main')).toContainText('search_issues… 12s');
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
