import type { Page, Route } from '@playwright/test';
import { test, expect } from '../support/merged-fixtures';
import { json, startRun, view } from '../support/live-run';

// Story 4.3a: an agent waiting on a found MCP server's key opens the drawer
// in its setup framing, with one password field per credential, Continue,
// Continue without this server, and Stop; and the "Search the MCP Registry"
// switch in Settings. Backend calls are mocked with page.route(); no real
// Claude call, registry or MCP server.

const SERVER = 'io.github.ptcg/pokemon-tcg-mcp';
const SETUP = {
  server: SERVER,
  scope: 'run',
  needs: [{ name: 'PTCG_API_KEY', description: 'API key from pokemontcg.io', kind: 'env' }],
  repo_url: 'https://github.com/ptcg/pokemon-tcg-mcp',
  website_url: 'https://pokemontcg.io',
  error: null,
};

function settingUp(more: Record<string, unknown> = {}) {
  return view({ main: 'waiting_input' }, 'executing', { main: { setup: { ...SETUP, ...more } } });
}

const drawer = (page: Page) => page.getByRole('dialog', { name: 'main' });
const row = (page: Page, id: string) => page.getByTestId(`run-agent-${id}`);

test.describe('Found servers: the setup pause', () => {
  test('[P0] the drawer asks for the key in a password field and sends it once', async ({ page }) => {
    const sent: unknown[] = [];
    await page.route('**/api/runs/run-1/agents/main/setup', (route: Route) => {
      sent.push(route.request().postDataJSON());
      return route.fulfill(json(view({ main: 'executing' }, 'executing')));
    });
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));

    await live.send(settingUp());
    const dialog = drawer(page);
    await expect(dialog).toHaveAttribute('data-framing', 'setup');
    await expect(dialog.getByTestId('setup-card')).toContainText(`${SERVER} needs a credential`);
    await expect(dialog.getByRole('link', { name: 'https://pokemontcg.io' })).toBeVisible();
    const field = dialog.getByLabel('PTCG_API_KEY');
    await expect(field).toHaveAttribute('type', 'password');
    await expect(field).toBeFocused();

    await dialog.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect(dialog.getByRole('alert')).toHaveText('Fill in every field, or continue without this server.');
    expect(sent).toEqual([]);

    await field.fill('sk-test-value');
    await dialog.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect.poll(() => sent).toEqual([{ server: SERVER, scope: 'run', values: { PTCG_API_KEY: 'sk-test-value' } }]);
  });

  test('[P0] Continue without this server skips it', async ({ page }) => {
    const sent: unknown[] = [];
    await page.route('**/api/runs/run-1/agents/main/setup', (route: Route) => {
      sent.push(route.request().postDataJSON());
      return route.fulfill(json(view({ main: 'executing' }, 'executing')));
    });
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));

    await live.send(settingUp());
    await drawer(page).getByRole('button', { name: 'Continue without this server' }).click();
    await expect.poll(() => sent).toEqual([{ server: SERVER, scope: 'run', skip: true }]);
  });

  test('[P0] a rejected key asks again with the reason and an empty field', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));

    await live.send(settingUp());
    await drawer(page).getByLabel('PTCG_API_KEY').fill('typed');
    await live.send(settingUp({ error: `${SERVER} didn't start with that key: the server answered HTTP 401` }));
    await expect(drawer(page).getByTestId('setup-error')).toHaveText(
      `${SERVER} didn't start with that key: the server answered HTTP 401`,
    );
    await expect(drawer(page).getByLabel('PTCG_API_KEY')).toHaveValue('');
  });
});

test.describe('Found servers: the row and the canvas', () => {
  test('[P0] the row says it needs setup, and its Setup button reopens the drawer', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(settingUp());
    await expect(drawer(page)).toHaveAttribute('data-framing', 'setup');

    await page.keyboard.press('Escape');
    await expect(drawer(page)).toHaveCount(0);
    await expect(row(page, 'main').getByTestId('agent-summary')).toHaveText(`Needs setup: ${SERVER} needs a key from you`);
    const button = page.getByRole('button', { name: `Set up ${SERVER} for main` });
    await expect(button).toHaveText('⚠ Setup');

    await button.click();
    await expect(drawer(page)).toHaveAttribute('data-framing', 'setup');
  });

  test('[P1] the canvas card shows Setup, not Question', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(settingUp());
    await page.keyboard.press('Escape');

    await page.getByRole('button', { name: 'canvas', exact: true }).click();
    const canvas = page.getByRole('group', { name: /^Canvas/ });
    await expect(canvas.getByText('⚠ Setup')).toBeVisible();
    await expect(canvas.getByText('? Question')).toHaveCount(0);
  });
});

test.describe('Settings: Search the MCP Registry', () => {
  test('[P0] the switch shows the saved setting and saves a change', async ({ page }) => {
    const saved: unknown[] = [];
    await page.route('**/api/settings/current', (route: Route) => route.fulfill(json({ items: [] })));
    await page.route('**/api/app-settings', (route: Route) => {
      if (route.request().method() === 'PUT') {
        saved.push(route.request().postDataJSON());
        return route.fulfill(json(route.request().postDataJSON()));
      }
      return route.fulfill(json({ registry_search: true }));
    });

    await page.goto('/');
    await page.getByRole('button', { name: 'Settings' }).click();
    const toggle = page.getByRole('switch', { name: 'Search the MCP Registry' });
    await expect(toggle).toHaveAttribute('aria-checked', 'true');

    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-checked', 'false');
    // Story 4.4: both settings are saved together.
    expect(saved).toEqual([{ registry_search: false, build_custom_servers: true }]);
  });
});

test('[P1] a failed save puts the switch back and says why', { annotation: [{ type: 'skipNetworkMonitoring' }] }, async ({ page }) => {
  await page.route('**/api/settings/current', (route: Route) => route.fulfill(json({ items: [] })));
  await page.route('**/api/app-settings', (route: Route) => {
    if (route.request().method() === 'PUT') {
      return route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'app_settings.save_failed', message: 'The settings could not be saved: disk full.', node_id: null }),
      });
    }
    return route.fulfill(json({ registry_search: true }));
  });

  await page.goto('/');
  await page.getByRole('button', { name: 'Settings' }).click();
  const toggle = page.getByRole('switch', { name: 'Search the MCP Registry' });
  await expect(toggle).toHaveAttribute('aria-checked', 'true');

  await toggle.click();
  // Scoped to the Settings drawer: Next adds its own empty route-announcer alert to every page.
  await expect(page.getByRole('dialog').getByRole('alert')).toHaveText('The settings could not be saved: disk full.');
  await expect(toggle).toHaveAttribute('aria-checked', 'true');
});
