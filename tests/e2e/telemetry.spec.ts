import type { Page } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';
import { startRun, view } from '../support/live-run';

// Story 3.5: expected vs actual tokens and time, per agent and for the run.
// Agents start at 10:00:00 and the page clock is stopped at 10:00:30, so
// elapsed time moves only when the test moves the clock. Every agent's
// approved estimate is 500 tokens and 2 s, so the run's is 1.5k and 6 s.

const START = '2026-12-15T10:00:30Z';
const row = (page: Page, id: string) => page.getByTestId(`run-agent-${id}`).getByTestId('agent-telemetry');
const totals = (page: Page) => page.getByTestId('run-telemetry');

const streaming = (output: number) =>
  view({ main: 'executing' }, 'executing', {
    main: { input_tokens: 1000, output_tokens: output, tokens_estimated: true },
  });

test.describe('Live telemetry', () => {
  test('[P0] a streaming agent shows rising tokens and ticking time against its estimate', async ({ page }) => {
    const live = await startRun(page, streaming(40), { clockTime: START });

    await expect(row(page, 'main')).toContainText('Tokens: at least 1k (in 1k · out at least 40) · estimated 500');
    await expect(row(page, 'main')).toContainText('Time: 30s · estimated 2s');
    await expect(totals(page)).toContainText('Whole run');
    await expect(totals(page)).toContainText('Tokens: at least 1k (in 1k · out at least 40) · estimated 1.5k');
    await expect(totals(page)).toContainText('Time: 30s · estimated 4s');

    await log.step('Waiting agents show their estimate and no timer');
    await expect(row(page, 'api-worker')).toContainText('Tokens: — · estimated 500');
    await expect(row(page, 'api-worker')).toContainText('Time: not started · estimated 2s');

    await log.step('Time ticks every second');
    await page.clock.runFor(3000);
    await expect(row(page, 'main')).toContainText('Time: 33s');
    await expect(totals(page)).toContainText('Time: 33s');
    await expect(row(page, 'api-worker')).toContainText('Time: not started');

    await log.step('Tokens follow the stream, and the totals follow them');
    await live.send(streaming(400));
    await expect(row(page, 'main')).toContainText('Tokens: at least 1.4k (in 1k · out at least 400)');
    await expect(totals(page)).toContainText('Tokens: at least 1.4k (in 1k · out at least 400) · estimated 1.5k');

    await log.step('The graph panel shows the same figures');
    await page.getByRole('button', { name: 'View graph for main' }).click();
    const panel = page.getByTestId('panel-telemetry');
    await expect(panel).toContainText('Tokens: at least 1.4k (in 1k · out at least 400) · estimated 500');
    await page.clock.runFor(2000);
    await expect(panel).toContainText('Time: 35s · estimated 2s');
  });

  test('[P0] a finished agent shows exact tokens and its time stops, with no warning over the estimate', async ({ page }) => {
    const live = await startRun(page, streaming(40), { clockTime: START });
    await expect(row(page, 'main')).toContainText('Time: 30s');

    await live.send(view({ main: 'completed', 'docs-worker': 'executing' }, 'executing', {
      'docs-worker': { input_tokens: 100, output_tokens: 1, tokens_estimated: true },
    }));
    await expect(row(page, 'main')).toContainText('Tokens: 1.5k (in 1.2k · out 300) · estimated 500');
    await expect(row(page, 'main')).toContainText('Time: done in 4s · estimated 2s');
    await page.clock.runFor(5000);
    await expect(row(page, 'main')).toContainText('Time: done in 4s');
    await expect(totals(page)).toContainText('Time: 35s');

    await log.step('Over the estimate: numbers only, in the same style as under it');
    const colour = (id: string) => row(page, id).evaluate((el) => getComputedStyle(el).color);
    expect(await colour('main')).toBe(await colour('docs-worker'));
    await expect(page.getByTestId('run-agent-main').getByRole('alert')).toHaveCount(0);

    await log.step('The run ends: its time stops at the run\'s end');
    await live.send(
      { ...view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed'), finished_at: '2026-12-15T10:00:09Z' },
      { end: true },
    );
    await expect(totals(page)).toContainText('Tokens: 4.5k (in 3.6k · out 900) · estimated 1.5k');
    await expect(totals(page)).toContainText('Time: 9s · estimated 4s');
    await page.clock.runFor(5000);
    await expect(totals(page)).toContainText('Time: 9s');
  });

  test('[P0] a stopped agent keeps cancelled tokens apart, and a failed one shows at least what it used', async ({ page }) => {
    await startRun(
      page,
      view({ main: 'cancelled', 'docs-worker': 'failed' }, 'executing', {
        main: { error: 'Stopped by you', cancelled_input_tokens: 1200, cancelled_output_tokens: 34 },
        'docs-worker': { error: 'Connection error.', input_tokens: 400, output_tokens: 600, tokens_estimated: true },
      }),
      { clockTime: START },
    );

    await expect(row(page, 'main')).toContainText('Tokens: — · estimated 500');
    await expect(row(page, 'main')).toContainText('at least 1,234 tokens cancelled');
    await expect(row(page, 'main')).toContainText('Time: stopped after 4s · estimated 2s');
    await expect(row(page, 'docs-worker')).toContainText('Tokens: at least 1k (in 400 · out at least 600) · estimated 500');
    await expect(row(page, 'docs-worker')).toContainText('Time: done in 4s');
    // Cancelled tokens are never part of actual.
    await expect(totals(page)).toContainText('Tokens: at least 1k (in 400 · out at least 600) · estimated 1.5k');
    await expect(totals(page)).toContainText('at least 1,234 tokens cancelled');

    await page.clock.runFor(3000);
    await expect(row(page, 'main')).toContainText('Time: stopped after 4s');
  });

  test('[P1] reused agents and runs without estimates say so', async ({ page }) => {
    await startRun(
      page,
      view({ main: 'completed', 'api-worker': 'executing' }, 'executing', {
        main: { kept_from: 'old', input_tokens: null, output_tokens: null, started_at: null, finished_at: null, estimated_tokens: null, estimated_duration_seconds: null },
        'docs-worker': { estimated_tokens: null, estimated_duration_seconds: null },
      }),
      { clockTime: START },
    );

    await expect(row(page, 'main')).toHaveText('Reused — no new tokens');
    // Left out of both totals.
    await expect(totals(page)).toContainText('Tokens: — · estimated 500');
    await expect(totals(page)).toContainText('1 reused agent not counted');
    await expect(row(page, 'docs-worker')).toContainText('Tokens: — · No estimate');
    await expect(row(page, 'docs-worker')).toContainText('Time: not started · No estimate');
  });

  test('[P1] a run from before estimates shows "No estimate" next to its actual figures', async ({ page }) => {
    const none = { estimated_tokens: undefined, estimated_duration_seconds: undefined };
    await startRun(
      page,
      view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed', {
        main: none, 'api-worker': none, 'docs-worker': none,
      }),
      { clockTime: START, end: true },
    );

    await expect(row(page, 'main')).toContainText('Tokens: 1.5k (in 1.2k · out 300) · No estimate');
    await expect(row(page, 'main')).toContainText('Time: done in 4s · No estimate');
    await expect(totals(page)).toContainText('Tokens: 4.5k (in 3.6k · out 900) · No estimate');
  });

  test('[P1] after a reload the figures are the same and the timer carries on from the start', async ({ page }) => {
    const live = await startRun(page, streaming(40), { clockTime: START });
    await expect(row(page, 'main')).toContainText('Time: 30s');
    await page.clock.runFor(2000);

    await page.reload();
    await expect.poll(async () => (await live.state()).open).toBe(1);
    await live.send(streaming(40));

    await expect(row(page, 'main')).toContainText('Tokens: at least 1k (in 1k · out at least 40) · estimated 500');
    await expect(row(page, 'main')).toContainText('Time: 32s');
    await page.clock.runFor(1000);
    await expect(row(page, 'main')).toContainText('Time: 33s');
  });

  test('[P1] the canvas card shows actual against expected tokens', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.getByRole('button', { name: 'canvas', exact: true }).click();
    const card = (id: string) => page.getByTestId(`card-${id}`);

    await expect(card('api-worker')).toContainText('Tokens — · estimated 500');
    await live.send(view({ main: 'completed' }, 'executing'));
    await expect(card('main')).toContainText('Tokens 1.5k · estimated 500');
  });

  test('[P1] long times show hours and large counts show millions', async ({ page }) => {
    await startRun(
      page,
      view({ main: 'executing' }, 'executing', {
        main: { input_tokens: 999_960, output_tokens: 0, tokens_estimated: true, estimated_tokens: 1_300_000, estimated_duration_seconds: 3605 },
      }),
      { clockTime: '2026-12-15T11:00:05Z' },
    );

    await expect(row(page, 'main')).toContainText('Tokens: at least 1M (in 1M · out at least 0) · estimated 1.3M');
    await expect(row(page, 'main')).toContainText('Time: 1h 0m 5s · estimated 1h 0m 5s');
    await expect(totals(page)).toContainText('estimated 1.3M');
    await expect(page.getByTestId('run-agent-main')).not.toContainText('1000k');
    await page.clock.runFor(60_000);
    await expect(row(page, 'main')).toContainText('Time: 1h 1m 5s');
  });

  test('[P1] canvas cards show reused agents and keep cancelled tokens next to the estimate', async ({ page }) => {
    await startRun(
      page,
      view({ main: 'completed', 'api-worker': 'cancelled', 'docs-worker': 'executing' }, 'executing', {
        main: { kept_from: 'old', input_tokens: null, output_tokens: null, started_at: null, finished_at: null, estimated_tokens: null, estimated_duration_seconds: null },
        'api-worker': { error: 'Stopped by you', cancelled_input_tokens: 1200, cancelled_output_tokens: 34 },
      }),
    );
    await page.getByRole('button', { name: 'canvas', exact: true }).click();
    const card = (id: string) => page.getByTestId(`card-${id}`);

    await expect(card('main')).toContainText('Reused — no new tokens');
    await expect(card('api-worker')).toContainText('Tokens — · estimated 500');
    await expect(card('api-worker')).toContainText('at least 1.2k cancelled');
  });

  test('[P0] a paused agent\'s clock stops and reads paused, and the wait shows apart', async ({ page }) => {
    const live = await startRun(
      page,
      view({ main: 'trouble' }, 'executing', {
        main: { trouble_reason: 'two auth libraries', pauses: [['2026-12-15T10:00:10Z', null]] },
      }),
      { clockTime: START },
    );
    // Escape the decision drawer that opens by itself.
    await expect(page.getByTestId('trouble-drawer')).toBeVisible();
    await page.keyboard.press('Escape');

    await expect(row(page, 'main')).toContainText('Time: 10s, paused · estimated 2s · waited 20s for you');
    await expect(totals(page)).toContainText('Time: 10s, paused · estimated 4s · waited 20s for you');

    await log.step('Only the wait moves while it is paused');
    await page.clock.runFor(3000);
    await expect(row(page, 'main')).toContainText('Time: 10s, paused · estimated 2s · waited 23s for you');
    await expect(totals(page)).toContainText('Time: 10s, paused · estimated 4s · waited 23s for you');

    await log.step('Pushed: the clock carries on from where it stopped');
    await live.send(
      view({ main: 'executing' }, 'executing', {
        main: { pauses: [['2026-12-15T10:00:10Z', '2026-12-15T10:00:33Z']] },
      }),
    );
    await page.clock.runFor(2000);
    await expect(row(page, 'main')).toContainText('Time: 12s · estimated 2s · waited 23s for you');
    await expect(row(page, 'main')).not.toContainText('paused');
  });

  test('[P0] an agent that worked 90s and waited 3h reads 90s against its estimate', async ({ page }) => {
    const waited = { pauses: [['2026-12-15T10:01:00Z', '2026-12-15T13:01:00Z']], finished_at: '2026-12-15T13:01:30Z' };
    await startRun(
      page,
      {
        ...view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed', { main: waited }),
        finished_at: '2026-12-15T13:01:30Z',
      },
      { clockTime: START, end: true },
    );

    await expect(row(page, 'main')).toContainText('Time: done in 1m 30s · estimated 2s · waited 3h 0m 0s for you');
    await expect(row(page, 'docs-worker')).toContainText('Time: done in 4s · estimated 2s');
    await expect(row(page, 'docs-worker')).not.toContainText('waited');
    // The run was blocked only on you for those 3 hours.
    await expect(totals(page)).toContainText('Time: 1m 30s · estimated 4s · waited 3h 0m 0s for you');
  });

  test('[P0] the run is not paused while another agent works, but the paused agent is', async ({ page }) => {
    await startRun(
      page,
      view({ main: 'trouble', 'docs-worker': 'executing' }, 'executing', {
        main: { trouble_reason: 'two auth libraries', pauses: [['2026-12-15T10:00:10Z', null]] },
      }),
      { clockTime: START },
    );
    await expect(page.getByTestId('trouble-drawer')).toBeVisible();
    await page.keyboard.press('Escape');

    await expect(row(page, 'main')).toContainText('Time: 10s, paused · estimated 2s · waited 20s for you');
    await expect(totals(page)).toContainText('Time: 30s · estimated 4s');
    await expect(totals(page)).not.toContainText('paused');
    await expect(totals(page)).not.toContainText('waited');
  });

  test('[P1] on a finished run, an agent with no end of its own stops at the run\'s end and is not paused', async ({ page }) => {
    await startRun(
      page,
      {
        ...view({ main: 'cancelled', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'cancelled', {
          main: { finished_at: null, pauses: [['2026-12-15T10:00:01Z', null]] },
        }),
        finished_at: '2026-12-15T10:00:09Z',
      },
      { clockTime: START, end: true },
    );

    await expect(row(page, 'main')).toContainText('Time: 1s · estimated 2s · waited 8s for you');
    await expect(row(page, 'main')).not.toContainText('paused');
    await expect(totals(page)).toContainText('Time: 4s · estimated 4s · waited 5s for you');
    await expect(totals(page)).not.toContainText('paused');
    await page.clock.runFor(5000);
    await expect(row(page, 'main')).toContainText('waited 8s for you');
  });

  test('[P2] a missing figure is read out as words', async ({ page }) => {
    await startRun(page, view({}, 'executing'), { clockTime: START });
    await expect(row(page, 'main').getByRole('img', { name: 'none yet' })).toHaveText('—');
  });
});
