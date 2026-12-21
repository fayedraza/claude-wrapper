import type { Page, Route } from '@playwright/test';
import { test, expect } from '../support/merged-fixtures';
import { json as ok, plan } from '../support/live-run';

// Story 1.5a: choosing the project. The E2E backend runs with
// CLAUDE_WRAPPER_CLAUDE_DIR set (the chooser is off there), so the chooser
// tests stub `/api/projects/*` with a small in-test backend. The last test
// checks the real, locked backend's header.

// Refusals (400/409) are part of these flows.
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

interface Project {
  path: string;
  name: string;
  branch: string | null;
  /** Story 1.5b: the git repo it is in; null when none. */
  repo_root: string | null;
}

interface Recent {
  path: string;
  name: string;
  opened_at: string;
  missing: boolean;
}

const HOME = '/home/dev';

const FOLDERS: Record<string, string[]> = {
  [HOME]: ['code', 'notes'],
  [`${HOME}/code`]: ['my-app', 'other-app'],
  [`${HOME}/code/my-app`]: [],
};

function name(path: string): string {
  return path.split('/').filter(Boolean).pop() ?? path;
}

/** A stand-in for the project endpoints, kept per test. */
async function stubProjects(page: Page, recent: Recent[] = []) {
  const state: { current: Project | null; chosen: string[] } = { current: null, chosen: [] };
  const json = (route: Route, status: number, body: unknown) =>
    route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
  const view = () => ({
    project: state.current,
    locked: false,
    problem: null,
    suggestion: null,
    allow_file_urls: false,
    git_available: true,
  });
  const refuse = (route: Route, status: number, code: string, message: string) =>
    json(route, status, { error_code: code, message, node_id: null });

  await page.route('**/api/projects/current', async (route) => {
    if (route.request().method() === 'GET') return json(route, 200, view());
    const { path, confirm_broad } = route.request().postDataJSON() as { path: string; confirm_broad: boolean };
    if (path === '/nope') return refuse(route, 400, 'project.invalid_folder', "That folder doesn't exist.");
    if (path === HOME && !confirm_broad) {
      return refuse(
        route,
        409,
        'project.needs_confirm',
        'This folder holds much more than one project. Agents could request any file in it; Pre-Flight still asks for each one.'
      );
    }
    state.chosen.push(path);
    // my-app is a git repo; the rest aren't.
    const repo = path.endsWith('my-app');
    state.current = { path, name: name(path), branch: repo ? 'main' : null, repo_root: repo ? path : null };
    return json(route, 200, view());
  });
  await page.route('**/api/projects/create', async (route) => {
    const { parent, name: folder, init } = route.request().postDataJSON() as {
      parent: string;
      name: string;
      init: boolean;
    };
    if (folder === 'my-app') {
      return refuse(route, 400, 'project.invalid_folder', 'A folder named my-app already exists there.');
    }
    const path = `${parent}/${folder}`;
    state.chosen.push(path);
    state.current = { path, name: folder, branch: init ? 'main' : null, repo_root: init ? path : null };
    return json(route, 200, view());
  });
  // Recents: what was opened here, newest first, then the given ones.
  await page.route('**/api/projects/recent', (route) => {
    const opened = [...state.chosen].reverse().filter((p, i, all) => all.indexOf(p) === i);
    const projects = [
      ...opened.map((path) => ({ path, name: name(path), opened_at: '2026-12-20T12:00:00Z', missing: false })),
      ...recent.filter((r) => !opened.includes(r.path)),
    ];
    return json(route, 200, { projects });
  });
  // Story 1.5b: opening my-app (a repo) shows the branch step.
  await page.route('**/api/projects/branches', (route) =>
    json(route, 200, {
      repo_root: state.current?.repo_root,
      current: 'main',
      detached: false,
      dirty: false,
      local: [{ name: 'main', current: true }],
      remote: [],
    })
  );
  await page.route('**/api/projects/browse**', (route) => {
    const url = new URL(route.request().url());
    const path = url.searchParams.get('path') ?? HOME;
    if (!(path in FOLDERS)) return refuse(route, 400, 'project.invalid_folder', "That folder doesn't exist.");
    const hidden = url.searchParams.get('show_hidden') === 'true';
    const entries = [...(FOLDERS[path] ?? []), ...(hidden ? ['.config'] : [])]
      .sort()
      .map((n) => ({ name: n, path: `${path}/${n}` }));
    const parent = path === '/' ? null : path.split('/').slice(0, -1).join('/') || '/';
    return json(route, 200, { path, parent, entries, truncated: false });
  });
  return state;
}

/** Story 1.5b: after opening a git repo the branch step asks; keep the branch. */
async function keepBranch(page: Page) {
  await page.getByRole('dialog', { name: 'Choose a branch' }).getByRole('button', { name: 'Keep main' }).click();
  await expect(page.getByRole('dialog', { name: 'Choose a branch' })).toHaveCount(0);
}

/** Story 1.5b: after opening a folder that isn't a repo, the offer to make one; decline it. */
async function declineRepo(page: Page) {
  await page.getByRole('dialog', { name: 'Create a git repo' }).getByRole('button', { name: 'Not now' }).click();
}

test.describe('Project chooser', () => {
  test('[P0] with no project, the chooser replaces the task box until one is opened', SKIP_NETWORK_MONITORING, async ({
    page,
  }) => {
    const state = await stubProjects(page);
    await page.goto('/');

    await expect(page.getByRole('heading', { name: 'Choose a project' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Decompose task' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Settings' })).toBeDisabled();
    await expect(page.getByText('No recent projects yet.')).toBeVisible();

    // A missing folder is refused with a plain message.
    await page.getByRole('textbox', { name: 'Folder path' }).fill('/nope');
    await page.getByRole('button', { name: 'Open', exact: true }).click();
    await expect(page.getByRole('main').getByRole('alert')).toHaveText("That folder doesn't exist.");

    await page.getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/my-app`);
    await page.getByRole('button', { name: 'Open', exact: true }).click();
    await keepBranch(page);

    const header = page.getByRole('group', { name: 'Current project' });
    await expect(header.getByTestId('current-project')).toHaveText('my-app');
    await expect(header.getByTestId('current-project')).toHaveAttribute('title', `${HOME}/code/my-app`);
    await expect(header.getByTestId('current-branch')).toHaveText('main');
    await expect(page.getByRole('button', { name: 'Decompose task' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Settings' })).toBeEnabled();
    expect(state.chosen).toEqual([`${HOME}/code/my-app`]);
  });

  test('[P0] a broad folder asks for a confirm first', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubProjects(page);
    await page.goto('/');

    await page.getByRole('textbox', { name: 'Folder path' }).fill(HOME);
    await page.getByRole('button', { name: 'Open', exact: true }).click();

    const confirm = page.getByRole('alertdialog');
    await expect(confirm).toContainText('Pre-Flight still asks for each one');
    expect(state.chosen).toEqual([]);
    await confirm.getByRole('button', { name: 'Open anyway' }).click();

    await expect(page.getByTestId('current-project')).toHaveText('dev');
    expect(state.chosen).toEqual([HOME]);
  });

  test('[P1] recent projects open, and a missing one cannot', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubProjects(page, [
      { path: `${HOME}/code/my-app`, name: 'my-app', opened_at: '2026-12-20T10:00:00Z', missing: false },
      { path: `${HOME}/old`, name: 'old', opened_at: '2026-12-19T10:00:00Z', missing: true },
    ]);
    await page.goto('/');

    const list = page.getByRole('list', { name: 'Recent projects' });
    const missing = list.getByRole('button', { name: /old/ });
    await expect(missing).toBeDisabled();
    await expect(missing).toContainText('Missing');

    await list.getByRole('button', { name: /my-app/ }).click();
    await expect(page.getByTestId('current-project')).toHaveText('my-app');
  });

  test('[P1] the folder browser walks folders and opens one', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubProjects(page);
    await page.goto('/');

    await page.getByRole('button', { name: 'Browse…' }).first().click();
    const browser = page.getByRole('group', { name: 'Folder browser' });
    const folders = browser.getByRole('list', { name: 'Folders' });
    await expect(folders.getByRole('button')).toHaveText(['code', 'notes']);

    await browser.getByRole('checkbox', { name: 'Show hidden folders' }).check();
    await expect(folders.getByRole('button')).toHaveText(['.config', 'code', 'notes']);

    await folders.getByRole('button', { name: 'code' }).click();
    await expect(folders.getByRole('button')).toHaveText(['.config', 'my-app', 'other-app']);
    await browser.getByRole('button', { name: 'Up' }).click();
    await expect(browser).toContainText(HOME);
    await folders.getByRole('button', { name: 'code' }).click();
    await folders.getByRole('button', { name: 'my-app' }).click();
    await expect(folders.getByRole('button')).toHaveText(['.config']);
    await browser.getByRole('button', { name: 'Open this folder' }).click();

    await expect(page.getByTestId('current-project')).toHaveText('my-app');
  });

  test('[P1] a new folder is created and opened; an existing name is refused', SKIP_NETWORK_MONITORING, async ({
    page,
  }) => {
    const state = await stubProjects(page);
    await page.goto('/');

    await page.getByRole('textbox', { name: 'Create it in' }).fill(`${HOME}/code`);
    await page.getByRole('textbox', { name: 'New folder name' }).fill('my-app');
    await page.getByRole('button', { name: 'Create and open' }).click();
    await expect(page.getByRole('main').getByRole('alert')).toHaveText('A folder named my-app already exists there.');

    await page.getByRole('textbox', { name: 'New folder name' }).fill('fresh-app');
    await page.getByRole('button', { name: 'Create and open' }).click();
    await expect(page.getByTestId('current-project')).toHaveText('fresh-app');
    expect(state.chosen).toEqual([`${HOME}/code/fresh-app`]);
  });

  test('[P1] Change opens the chooser and switches project', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubProjects(page, [
      { path: `${HOME}/code/other-app`, name: 'other-app', opened_at: '2026-12-20T10:00:00Z', missing: false },
    ]);
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/my-app`);
    await page.getByRole('button', { name: 'Open', exact: true }).click();
    await expect(page.getByTestId('current-project')).toHaveText('my-app');
    await keepBranch(page);

    await page.getByRole('button', { name: 'Change' }).click();
    const dialog = page.getByRole('dialog', { name: 'Change project' });
    await dialog.getByRole('list', { name: 'Recent projects' }).getByRole('button', { name: /other-app/ }).click();

    await expect(dialog).toHaveCount(0);
    await expect(page.getByTestId('current-project')).toHaveText('other-app');
    await expect(page.getByTestId('current-branch')).toHaveCount(0);
  });

  test('[P0] switching project drops the plan, its review and the open run', SKIP_NETWORK_MONITORING, async ({
    page,
  }) => {
    await stubProjects(page);
    await page.route('**/api/meta-planner/decompose', (route) => route.fulfill(ok(plan)));
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/my-app`);
    await page.getByRole('button', { name: 'Open', exact: true }).click();
    await keepBranch(page);

    await page.getByLabel('Describe the task you want to get done').fill('add OAuth2 login');
    await page.getByRole('button', { name: 'Decompose task' }).click();
    await expect(page.getByText('Proposed agents')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Review access' })).toBeVisible();

    await page.getByRole('button', { name: 'Change' }).click();
    await page.getByRole('dialog', { name: 'Change project' }).getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/other-app`);
    await page.getByRole('dialog', { name: 'Change project' }).getByRole('button', { name: 'Open', exact: true }).click();

    await expect(page.getByTestId('current-project')).toHaveText('other-app');
    await expect(page.getByText('Proposed agents')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Review access' })).toHaveCount(0);
    await expect(page.getByRole('dialog', { name: 'Change project' })).toHaveCount(0);
    await declineRepo(page);
    await expect(page.getByRole('dialog')).toHaveCount(0);
  });

  test('[P1] switching project closes the run on show', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubProjects(page);
    await page.route('**/api/runs/*/events', (route) => route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ error_code: 'runs.not_found', message: 'Run was not found.', node_id: null }) }));
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/my-app`);
    await page.getByRole('button', { name: 'Open', exact: true }).click();
    await expect(page.getByTestId('current-project')).toHaveText('my-app');

    await page.goto('/?run=gone');
    await expect(page.getByText('This run is no longer stored', { exact: false })).toBeVisible();
    await page.getByRole('button', { name: 'Change' }).click();
    const dialog = page.getByRole('dialog', { name: 'Change project' });
    await dialog.getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/other-app`);
    await dialog.getByRole('button', { name: 'Open', exact: true }).click();

    await expect(page).toHaveURL(/\/$/);
    await expect(page.getByText('This run is no longer stored', { exact: false })).toHaveCount(0);
  });

  test('[P1] recent projects update after opening one', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubProjects(page, [
      { path: `${HOME}/code/other-app`, name: 'other-app', opened_at: '2026-12-19T10:00:00Z', missing: false },
    ]);
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/my-app`);
    await page.getByRole('button', { name: 'Open', exact: true }).click();
    await expect(page.getByTestId('current-project')).toHaveText('my-app');
    await keepBranch(page);

    await page.getByRole('button', { name: 'Change' }).click();
    const recent = page.getByRole('dialog', { name: 'Change project' }).getByRole('list', { name: 'Recent projects' });
    await expect(recent.getByRole('button')).toHaveCount(2);
    await expect(recent.getByRole('button').first()).toContainText('my-app');
    await expect(recent.getByRole('button').nth(1)).toContainText('other-app');
  });

  test('[P1] the browser falls back to home, and Home always goes there', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubProjects(page);
    await page.goto('/');

    await page.getByRole('textbox', { name: 'Folder path' }).fill('/nope');
    await page.getByRole('button', { name: 'Browse…' }).first().click();
    const browser = page.getByRole('group', { name: 'Folder browser' });
    await expect(browser.getByRole('alert')).toHaveText("That folder doesn't exist. Showing your home folder instead.");
    const folders = browser.getByRole('list', { name: 'Folders' });
    await expect(folders.getByRole('button')).toHaveText(['code', 'notes']);

    await folders.getByRole('button', { name: 'code' }).click();
    await expect(folders.getByRole('button')).toHaveText(['my-app', 'other-app']);
    await expect(browser.getByRole('alert')).toHaveCount(0);
    await browser.getByRole('button', { name: 'Home' }).click();
    await expect(folders.getByRole('button')).toHaveText(['code', 'notes']);
  });

  test('[P1] the broad-folder confirm works by keyboard', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubProjects(page);
    await page.goto('/');
    const input = page.getByRole('textbox', { name: 'Folder path' });

    await input.fill(HOME);
    await input.press('Enter');
    const confirm = page.getByRole('alertdialog');
    await expect(confirm).toBeFocused();

    // Escape cancels the confirm and returns to the path.
    await page.keyboard.press('Escape');
    await expect(confirm).toHaveCount(0);
    await expect(input).toBeFocused();
    expect(state.chosen).toEqual([]);

    await input.press('Enter');
    await expect(confirm).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(confirm.getByRole('button', { name: 'Open anyway' })).toBeFocused();
    await page.keyboard.press('Enter');

    await expect(page.getByTestId('current-project')).toHaveText('dev');
    expect(state.chosen).toEqual([HOME]);
  });

  test('[P1] with CLAUDE_WRAPPER_CLAUDE_DIR set, the header shows that project and Change is off', async ({
    page,
  }) => {
    await page.goto('/');

    await expect(page.getByTestId('current-project')).toHaveText('e2e-workspace');
    await expect(page.getByRole('button', { name: 'Change' })).toBeDisabled();
    await expect(page.getByRole('button', { name: 'Decompose task' })).toBeVisible();
  });
});
