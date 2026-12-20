import type { Page, Route } from '@playwright/test';
import { test, expect } from '../support/merged-fixtures';
import { json, startRun, view } from '../support/live-run';

// Story 3.7: an agent in trouble opens a decision drawer, by itself or from
// its row's Decide button, with its reason, tokens, time and reasoning, and
// Push or Cancel. Backend calls are mocked with page.route(); live updates
// come from the fake stream in live-run.ts. No real Claude call, no Redis.

const row = (page: Page, id: string) => page.getByTestId(`run-agent-${id}`);
const drawer = (page: Page) => page.getByTestId('trouble-drawer');
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

const THOUGHT = 'Two auth libraries are pinned; picking one would be a guess.';

function troubled(agentId = 'main', more: Record<string, unknown> = {}) {
  return view({ main: 'executing', [agentId]: 'trouble' }, 'executing', {
    [agentId]: {
      trouble_reason: 'two auth libraries',
      thinking: THOUGHT,
      thinking_available: true,
      input_tokens: 1200,
      output_tokens: 34,
      tokens_estimated: true,
      ...more,
    },
  });
}

test.describe('Trouble: push or cancel', () => {
  test('[P0] the drawer opens by itself with the reason, figures and reasoning', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'), { clockTime: '2026-12-15T10:01:05Z' });
    await expect(drawer(page)).toHaveCount(0);

    // Paused at 10:01:00, five seconds ago.
    await live.send(troubled('main', { pauses: [['2026-12-15T10:01:00Z', null]] }));
    const dialog = page.getByRole('dialog', { name: 'main' });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByText('trouble, needs a decision')).toBeVisible();
    await expect(dialog.getByTestId('trouble-reason')).toHaveText('two auth libraries');
    await expect(dialog.getByTestId('trouble-stats')).toContainText('Tokens used');
    await expect(dialog.getByTestId('trouble-stats')).toContainText('at least 1,234');
    // Working time stops at the pause; the wait is shown apart.
    const card = (label: string) => dialog.getByTestId('trouble-stats').locator('div').filter({ has: page.getByRole('term').filter({ hasText: label }) });
    await expect(card('Time working').getByRole('term')).toHaveText('Time working');
    await expect(card('Time working').getByRole('definition')).toHaveText('1m 0s');
    await expect(card('Waiting for you').getByRole('term')).toHaveText('Waiting for you');
    await expect(card('Waiting for you').getByRole('definition')).toHaveText('5s');
    await page.clock.runFor(2000);
    await expect(card('Time working').getByRole('definition')).toHaveText('1m 0s');
    await expect(card('Waiting for you').getByRole('definition')).toHaveText('7s');
    await expect(dialog.getByTestId('trouble-reasoning')).toContainText(THOUGHT);
    await expect(dialog.getByRole('button', { name: 'Push forward with this guidance' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Cancel this agent' })).toBeVisible();
    await expect(dialog.getByLabel('Guidance (optional)')).toBeFocused();
  });

  test('[P0] closing leaves it in trouble, with a ring, the reason and Decide', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(troubled());
    await expect(drawer(page)).toBeVisible();

    await page.keyboard.press('Escape');
    await expect(drawer(page)).toHaveCount(0);
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'trouble');
    await expect(row(page, 'main').getByText('trouble, needs a decision')).toBeVisible();
    await expect(row(page, 'main').getByTestId('agent-summary')).toHaveText('Needs your decision: two auth libraries');

    // A later update doesn't open it again by itself.
    await live.send(troubled('main', { output_tokens: 40 }));
    await expect(drawer(page)).toHaveCount(0);

    const decide = page.getByRole('button', { name: 'Decide on main' });
    await decide.focus();
    await page.keyboard.press('Enter');
    await expect(drawer(page)).toBeVisible();
    // Focus stays inside: Tab from the last control goes back to the first.
    await page.getByRole('button', { name: 'Cancel this agent' }).focus();
    await page.keyboard.press('Tab');
    await expect(drawer(page).getByRole('button', { name: 'Close' })).toBeFocused();
    await drawer(page).getByRole('button', { name: 'Close' }).click();
    await expect(drawer(page)).toHaveCount(0);
    await expect(decide).toBeFocused();
  });

  test('[P0] push sends the guidance, then the drawer goes as it resumes', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    const bodies: unknown[] = [];
    await page.route('**/api/runs/run-1/agents/main/push', (route: Route) => {
      bodies.push(route.request().postDataJSON());
      return route.fulfill(json({}));
    });
    await live.send(troubled());

    await drawer(page).getByLabel('Guidance (optional)').fill('use bcrypt');
    await drawer(page).getByRole('button', { name: 'Push forward with this guidance' }).click();
    // Saved: the drawer goes without waiting for the live update.
    await expect(drawer(page)).toHaveCount(0);
    expect(bodies).toEqual([{ guidance: 'use bcrypt' }]);

    await live.send(view({ main: 'executing' }, 'executing'));
    await expect(row(page, 'main')).toHaveAttribute('data-status', 'executing');
    await expect(page.getByRole('button', { name: 'Decide on main' })).toHaveCount(0);
  });

  test('[P1] push with no guidance means continue', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    const bodies: unknown[] = [];
    await page.route('**/api/runs/run-1/agents/main/push', (route: Route) => {
      bodies.push(route.request().postDataJSON());
      return route.fulfill(json({}));
    });
    await live.send(troubled());

    await drawer(page).getByRole('button', { name: 'Push forward with this guidance' }).click();
    await expect.poll(() => bodies).toEqual([{ guidance: '' }]);
  });

  test('[P0] cancel ends it like Stop and cancels what depends on it', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    const posts: string[] = [];
    await page.route('**/api/runs/run-1/agents/main/cancel', (route: Route) => {
      posts.push(new URL(route.request().url()).pathname);
      return route.fulfill(json({}));
    });
    await live.send(troubled());

    await drawer(page).getByRole('button', { name: 'Cancel this agent' }).click();
    await expect(drawer(page)).toHaveCount(0);
    await live.send(
      view({ main: 'cancelled', 'api-worker': 'cancelled' }, 'executing', {
        main: { error: 'Stopped by you' },
        'api-worker': { error: 'Not run because you stopped main.' },
      }),
    );
    await expect(drawer(page)).toHaveCount(0);
    await expect(row(page, 'main').getByTestId('agent-summary')).toHaveText('Stopped by you');
    await expect(row(page, 'api-worker').getByTestId('agent-summary')).toHaveText('Not run because you stopped main.');
    expect(posts).toEqual(['/api/runs/run-1/agents/main/cancel']);
  });

  test('[P0] a push that fails says so under the button and leaves it in trouble', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.route('**/api/runs/run-1/agents/main/push', (route: Route) =>
      route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'runs.store_unavailable', message: 'Redis is not reachable.', node_id: null }),
      }),
    );
    await live.send(troubled());

    await drawer(page).getByRole('button', { name: 'Push forward with this guidance' }).click();
    await expect(drawer(page).getByRole('alert')).toHaveText('Not pushed. Redis is not reachable.');
    await expect(drawer(page).getByRole('button', { name: 'Push forward with this guidance' })).toBeVisible();
    await expect(drawer(page)).toBeVisible();
  });

  test('[P1] with another panel open it doesn\'t open by itself', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing', 'docs-worker': 'executing' }, 'executing'));
    await page.getByRole('button', { name: 'View graph for main' }).click();
    await expect(page.getByRole('dialog', { name: 'Context graph: main' })).toBeVisible();

    await live.send(troubled('docs-worker'));
    await expect(drawer(page)).toHaveCount(0);
    await expect(page.getByRole('dialog', { name: 'Context graph: main' })).toBeVisible();

    await page.keyboard.press('Escape');
    await expect(drawer(page)).toHaveCount(0);
    await expect(row(page, 'docs-worker').getByTestId('agent-summary')).toHaveText('Needs your decision: two auth libraries');
    await page.getByRole('button', { name: 'Decide on docs-worker' }).click();
    await expect(page.getByRole('dialog', { name: 'docs-worker' })).toBeVisible();
  });

  test('[P1] a model without visible reasoning says so', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(troubled('main', { thinking: null, thinking_available: false }));

    await expect(drawer(page).getByTestId('trouble-reasoning')).toContainText("Reasoning isn't available for this model.");
  });

  test('[P0] a push that loses to a cancel shows why and leaves the drawer usable', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await page.route('**/api/runs/run-1/agents/main/push', (route: Route) =>
      route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({
          error_code: 'runs.not_in_trouble',
          message: "This agent isn't waiting for a decision any more.",
          node_id: null,
        }),
      }),
    );
    await live.send(troubled());

    await drawer(page).getByRole('button', { name: 'Push forward with this guidance' }).click();
    await expect(drawer(page).getByRole('alert')).toHaveText("Not pushed. This agent isn't waiting for a decision any more.");
    await expect(drawer(page).getByRole('button', { name: 'Cancel this agent' })).toBeEnabled();
    await drawer(page).getByLabel('Guidance (optional)').fill('still usable');
    await expect(drawer(page).getByLabel('Guidance (optional)')).toHaveValue('still usable');
  });

  test('[P1] two agents in trouble: one drawer at a time, the other row shows Decide', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing', 'docs-worker': 'executing' }, 'executing'));
    const both = view({ main: 'trouble', 'docs-worker': 'trouble' }, 'executing', {
      main: { trouble_reason: 'two auth libraries' },
      'docs-worker': { trouble_reason: 'which docs format', trouble_kind: 'failure' },
    });
    await live.send(both);

    await expect(page.getByTestId('trouble-drawer')).toHaveCount(1);
    await expect(page.getByRole('dialog', { name: 'main' })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('button', { name: 'Decide on main' })).toBeVisible();
    await page.getByRole('button', { name: 'Decide on docs-worker' }).click();
    const other = page.getByRole('dialog', { name: 'docs-worker' });
    await expect(other).toBeVisible();
    await expect(page.getByTestId('trouble-drawer')).toHaveCount(1);
    await expect(other.getByText("This agent's call to Claude stopped before it finished.", { exact: false })).toBeVisible();
  });

  test('[P1] the guidance typed survives closing and reopening', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(troubled());

    await drawer(page).getByLabel('Guidance (optional)').fill('use bcrypt 4');
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: 'Decide on main' }).click();
    await expect(drawer(page).getByLabel('Guidance (optional)')).toHaveValue('use bcrypt 4');
  });
});
