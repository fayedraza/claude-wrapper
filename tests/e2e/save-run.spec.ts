import type { Page, Route } from '@playwright/test';
import { test, expect } from '../support/merged-fixtures';

// Story 3.11: save a run as files, and list saved runs. All mocked: nothing
// is written to the project.

const json = (body: unknown, status = 200) => ({ status, contentType: 'application/json', body: JSON.stringify(body) });
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };
const FOLDER = 'claude-wrapper-output/runs/2026-12-15-add-login';

const run = {
  run_id: 'r1', plan_id: 'p', intent: 'add login', model: 'm', model_source: null, status: 'completed',
  created_at: '2026-12-15T10:00:00Z', finished_at: '2026-12-15T10:05:00Z', can_resume: false,
  git_commit: 'abcdef1234567890', git_dirty: true,
  agents: [{
    agent_id: 'main', responsibility: 'main work', depends_on: [], nodes: [], status: 'completed', result: 'Done', error: null,
    input_tokens: 1, output_tokens: 1, started_at: null, finished_at: null,
  }],
};
const preview = {
  folder: FOLDER, updating: false, secrets: [],
  files: [{ path: 'run.md', bytes: 500 }, { path: 'agents/main.md', bytes: 2048 }],
};

async function openSave(page: Page, shown: unknown, shownRun: unknown = run) {
  const saves: unknown[] = [];
  await page.route('**/api/runs/r1/events', (route: Route) =>
    route.fulfill({ status: 200, contentType: 'text/event-stream', body: `event: run\ndata: ${JSON.stringify(shownRun)}\n\n` }),
  );
  await page.route('**/api/runs/r1/save', (route: Route) => {
    if (route.request().method() === 'GET') return route.fulfill(json(shown));
    saves.push(route.request().postDataJSON());
    return route.fulfill(json({ folder: FOLDER }));
  });
  await page.goto('/?run=r1');
  const button = page.getByRole('button', { name: 'Save run' });
  await button.focus();
  await page.keyboard.press('Enter');
  return { panel: page.getByRole('region', { name: 'Save run' }), saves };
}

test.describe('Save a run', () => {
  test('[P0] previews the files, saves them by keyboard, and says where', async ({ page }) => {
    const { panel, saves } = await openSave(page, preview);

    await expect(page.getByText('Started from commit abcdef1 with uncommitted changes.')).toBeVisible();
    await expect(panel.getByText(`Creates ${FOLDER}`)).toBeVisible();
    await panel.getByText('2 files, 2.5 KB').click();
    await expect(panel.getByText('agents/main.md (2.0 KB)')).toBeVisible();
    await expect(panel.getByText('The check can miss some', { exact: false })).toBeVisible();
    expect(saves).toEqual([]);

    await panel.getByRole('button', { name: 'Save files' }).focus();
    await page.keyboard.press('Enter');
    await expect(panel.getByRole('status')).toContainText(`Saved to ${FOLDER}.`);
    await expect(panel.getByRole('status')).toBeFocused();
    expect(saves).toEqual([{ hide_secrets: true }]);
  });

  test('[P0] possible secrets are listed and hidden unless unticked', async ({ page }) => {
    const { panel, saves } = await openSave(page, {
      ...preview,
      updating: true,
      secrets: [{ kind: 'GitHub token', agent_id: 'main', starts_with: 'ghp_' }],
    });

    await expect(panel.getByText(`Updates the files already in ${FOLDER}`)).toBeVisible();
    await expect(panel.getByText('1 possible secret found')).toBeVisible();
    await expect(panel.getByText('GitHub token in main, starting with ghp_…')).toBeVisible();
    const hide = panel.getByRole('checkbox', { name: /Hide these/ });
    await expect(hide).toBeChecked();
    await hide.uncheck();
    await panel.getByRole('button', { name: 'Save files' }).click();

    await expect(panel.getByRole('status')).toBeVisible();
    expect(saves).toEqual([{ hide_secrets: false }]);
  });

  test('[P0] an active run has no Save button', async ({ page }) => {
    await page.route('**/api/runs/r1/events', (route: Route) =>
      route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        body: `event: run\ndata: ${JSON.stringify({ ...run, status: 'executing', finished_at: null })}\n\n`,
      }),
    );
    await page.goto('/?run=r1');

    await expect(page.getByTestId('run-agent-main')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Save run' })).toHaveCount(0);
  });

  test('[P1] a failed save says why and can be pressed again', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const { panel } = await openSave(page, preview);
    await expect(panel.getByRole('button', { name: 'Save files' })).toBeVisible();
    const message = 'The run could not be saved: No space left on device.';
    await page.route('**/api/runs/r1/save', (route: Route) =>
      route.fulfill(json({ error_code: 'runs.save_failed', message, node_id: null }, 500)),
    );

    await panel.getByRole('button', { name: 'Save files' }).click();

    await expect(panel.getByRole('alert')).toHaveText(message);
    await expect(panel.getByRole('button', { name: 'Save files' })).toBeFocused();
  });

  test('[P0] the list shows saved, unreadable, and Redis-down states', async ({ page }) => {
    await page.route('**/api/runs', (route: Route) =>
      route.fulfill(json({
        store_error: 'Run storage (Redis) is not reachable.',
        runs: [
          { run_id: 'r1', readable: true, intent: 'add login', status: 'completed', created_at: run.created_at, agent_count: 1, completed_count: 1, saved_in: FOLDER },
          { run_id: '', readable: false, intent: '', status: null, created_at: null, agent_count: 0, completed_count: 0, saved_in: 'claude-wrapper-output/runs/odd', problem: 'It was saved by a newer version of Claude Wrapper.' },
        ],
      })),
    );
    await page.goto('/');
    await page.getByRole('button', { name: 'Runs', exact: true }).click();
    const drawer = page.getByRole('dialog', { name: 'Runs' });

    await expect(drawer.getByRole('link', { name: /add login/ })).toContainText('Saved');
    await expect(drawer.getByText("claude-wrapper-output/runs/odd can't be opened. It was saved by a newer version")).toBeVisible();
    await expect(drawer.getByRole('alert')).toContainText('Only saved runs can be shown.');
    await expect(drawer.getByRole('button', { name: 'Try again' })).toBeVisible();
  });
});
