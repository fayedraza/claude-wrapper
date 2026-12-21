import type { Page, Route } from '@playwright/test';
import { test, expect } from '../support/merged-fixtures';

// Story 1.5b: git actions in the project chooser -- clone (progress and
// cancel), the branch step and creating a repo. The E2E backend runs with
// CLAUDE_WRAPPER_CLAUDE_DIR set (the chooser is off there), so these stub
// `/api/projects/*` with a small in-test backend that follows the real
// contract. Real git is covered by backend/tests/api/test_project_git.py.

// Refusals (400/409) are part of these flows.
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

const HOME = '/home/dev';

interface Project {
  path: string;
  name: string;
  branch: string | null;
  repo_root: string | null;
}

interface Options {
  /** The project already chosen when the page loads. */
  current?: Project | null;
  dirty?: boolean;
  /** A run of the project is executing: branch changes need a confirm. */
  running?: boolean;
  allowFileUrls?: boolean;
  /** What a new folder's create reply says about `git init`. */
  createReply?: { git_error?: string; notice?: string };
}

type CloneState = 'running' | 'cancelling' | 'succeeded' | 'failed' | 'cancelled';

function name(path: string): string {
  return path.split('/').filter(Boolean).pop() ?? path;
}

/** A stand-in for the project endpoints, kept per test. */
async function stubGit(page: Page, options: Options = {}) {
  const state = {
    current: options.current ?? null,
    local: ['dev', 'main'],
    remote: ['origin/feature'],
    clone: null as null | { id: string; state: CloneState; target: string; progress: string; error: string | null },
    // Polls of a running clone before it ends; Infinity holds it running.
    clonePolls: Infinity,
    // How a clone ends once its polls are up.
    cloneEnd: 'succeeded' as 'succeeded' | 'failed',
    polls: 0,
    cloneRequests: [] as { url: string; parent: string; name: string; confirm_broad: boolean }[],
    deletes: 0,
    chosen: [] as string[],
    changes: [] as { name: string; create: boolean; confirm_running: boolean }[],
    inits: 0,
    createdWithInit: [] as boolean[],
  };
  const json = (route: Route, status: number, body: unknown) =>
    route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
  const view = () => ({
    project: state.current,
    locked: false,
    problem: null,
    suggestion: null,
    allow_file_urls: options.allowFileUrls ?? false,
    git_available: true,
    git_error: null,
    notice: null,
  });
  const refuse = (route: Route, status: number, code: string, message: string) =>
    json(route, status, { error_code: code, message, node_id: null });
  const cloneView = () => ({ ...state.clone, created_target: true });
  const isRepo = (path: string) => path.endsWith('repo-app') || path.includes('/mono/') || path.endsWith('cool-repo');

  await page.route('**/api/projects/current', async (route) => {
    if (route.request().method() === 'GET') return json(route, 200, view());
    const { path } = route.request().postDataJSON() as { path: string };
    state.chosen.push(path);
    const root = path.includes('/mono/') ? `${HOME}/code/mono` : path;
    state.current = {
      path,
      name: name(path),
      branch: isRepo(path) ? 'main' : null,
      repo_root: isRepo(path) ? root : null,
    };
    return json(route, 200, view());
  });
  await page.route('**/api/projects/recent', (route) => json(route, 200, { projects: [] }));
  await page.route('**/api/projects/create', async (route) => {
    const body = route.request().postDataJSON() as { parent: string; name: string; init: boolean };
    state.createdWithInit.push(body.init);
    const path = `${body.parent}/${body.name}`;
    const made = body.init && !options.createReply;
    state.current = { path, name: body.name, branch: made ? 'main' : null, repo_root: made ? path : null };
    return json(route, 200, { ...view(), ...options.createReply });
  });
  await page.route('**/api/projects/clone', async (route) => {
    const body = route.request().postDataJSON() as { url: string; parent: string; name: string; confirm_broad: boolean };
    state.cloneRequests.push(body);
    if (body.url.startsWith('ftp:')) return refuse(route, 400, 'project.git_failed', 'Only https, ssh or git@ URLs.');
    if (body.name === 'dev' && body.parent === '/home' && !body.confirm_broad) {
      return refuse(
        route,
        409,
        'project.needs_confirm',
        'This folder holds much more than one project. Agents could request any file in it; Pre-Flight still asks for each one.'
      );
    }
    state.clone = { id: 'job-1', state: 'running', target: `${body.parent}/${body.name}`, progress: '', error: null };
    state.polls = 0;
    return json(route, 200, cloneView());
  });
  await page.route('**/api/projects/clone/*', async (route) => {
    const clone = state.clone!;
    if (route.request().method() === 'DELETE') {
      state.deletes += 1;
      clone.state = 'cancelled';
      return json(route, 200, cloneView());
    }
    if (clone.state === 'running') {
      state.polls += 1;
      clone.progress = `Receiving objects:  ${Math.min(state.polls * 25, 100)}% (${state.polls}/4)`;
      if (state.polls >= state.clonePolls) {
        clone.state = state.cloneEnd;
        if (state.cloneEnd === 'failed') {
          clone.error = "fatal: repository 'https://github.com/you/nope.git/' not found";
        }
      }
    }
    return json(route, 200, cloneView());
  });
  await page.route('**/api/projects/branches', (route) => {
    const branch = state.current?.branch ?? null;
    const current = branch === 'HEAD' ? null : branch;
    return json(route, 200, {
      repo_root: state.current?.repo_root,
      current,
      detached: current === null,
      dirty: options.dirty ?? false,
      local: state.local.map((n) => ({ name: n, current: n === current })),
      remote: state.remote.map((n) => ({ name: n, current: false })),
    });
  });
  await page.route('**/api/projects/branch', async (route) => {
    const body = route.request().postDataJSON() as { name: string; create: boolean; confirm_running: boolean };
    state.changes.push(body);
    if (options.running && !body.confirm_running) {
      const ask = body.create ? 'Create the branch anyway?' : 'Switch anyway?';
      return refuse(
        route,
        409,
        'project.run_executing',
        `A run is using this project. Agents that haven't started yet will read files from the new branch. ${ask}`
      );
    }
    const local = body.name.startsWith('origin/') ? body.name.slice('origin/'.length) : body.name;
    if (!state.local.includes(local)) state.local.push(local);
    state.remote = state.remote.filter((r) => r !== body.name);
    state.current = { ...state.current!, branch: local };
    return json(route, 200, {
      current: view(),
      branches: {
        repo_root: state.current.repo_root,
        current: local,
        detached: false,
        dirty: false,
        local: state.local.map((n) => ({ name: n, current: n === local })),
        remote: state.remote.map((n) => ({ name: n, current: false })),
      },
    });
  });
  await page.route('**/api/projects/init', async (route) => {
    state.inits += 1;
    state.current = { ...state.current!, branch: 'main', repo_root: state.current!.path };
    return json(route, 200, view());
  });
  return state;
}

const REPO: Project = { path: `${HOME}/code/repo-app`, name: 'repo-app', branch: 'main', repo_root: `${HOME}/code/repo-app` };

async function fillClone(page: Page, url: string, parent = `${HOME}/code`) {
  const form = page.getByRole('form', { name: 'Clone a repo' });
  await form.getByRole('textbox', { name: 'Repo URL' }).fill(url);
  await form.getByRole('textbox', { name: 'Clone it into' }).fill(parent);
  return form;
}

test.describe('Project chooser: git actions', () => {
  test('[P0] a clone shows progress, is opened, then asks for a branch', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubGit(page);
    state.clonePolls = 3;
    await page.goto('/');

    const form = await fillClone(page, 'git@github.com:you/cool-repo.git');
    // The name defaults from the repo.
    await expect(form.getByRole('textbox', { name: 'Clone folder name' })).toHaveValue('cool-repo');
    await form.getByRole('button', { name: 'Clone and open' }).click();

    await expect(page.getByRole('status', { name: 'Clone progress' })).toContainText('Cloning…');
    await expect(page.getByTestId('clone-progress')).toContainText('Receiving objects');
    // While it runs, the other ways to choose wait.
    await expect(page.getByRole('button', { name: 'Create and open' })).toBeDisabled();

    const step = page.getByRole('dialog', { name: 'Choose a branch' });
    await expect(step).toBeVisible();
    // The chooser opened the finished clone itself.
    expect(state.chosen).toEqual([`${HOME}/code/cool-repo`]);
    await expect(page.getByTestId('current-project')).toHaveText('cool-repo');
    await expect(step).toContainText("Checked out the repo's default branch, main.");
    await expect(step.getByRole('radio', { name: 'main' })).toBeChecked();
    await expect(step).toContainText('Remote branches as of your last fetch');
    await step.getByRole('button', { name: 'Keep main' }).click();
    await expect(step).toHaveCount(0);
    await expect(page.getByTestId('project-notice')).toContainText('Agents will use main.');
    expect(state.changes).toEqual([]);
  });

  test('[P0] cancelling a clone stops it', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubGit(page);
    await page.goto('/');

    await (await fillClone(page, 'https://github.com/you/slow.git')).getByRole('button', { name: 'Clone and open' }).click();
    await expect(page.getByTestId('clone-progress')).toBeVisible();

    await page.getByRole('button', { name: 'Cancel clone' }).click();
    await expect(page.getByText('Clone cancelled; its folder was removed.')).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Choose a project' })).toBeVisible();
    expect(state.deletes).toBe(1);
    expect(state.chosen).toEqual([]);
  });

  test('[P1] closing the chooser mid-clone stops the clone', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubGit(page, { current: REPO });
    await page.goto('/');

    await page.getByRole('button', { name: 'Change' }).click();
    const dialog = page.getByRole('dialog', { name: 'Change project' });
    await dialog.getByRole('textbox', { name: 'Repo URL' }).fill('https://github.com/you/slow.git');
    await dialog.getByRole('textbox', { name: 'Clone it into' }).fill(`${HOME}/code`);
    await dialog.getByRole('button', { name: 'Clone and open' }).click();
    await expect(dialog.getByTestId('clone-progress')).toBeVisible();

    const deleted = page.waitForRequest((r) => r.url().includes('/api/projects/clone/') && r.method() === 'DELETE');
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    await deleted;
    await expect(page.getByTestId('current-project')).toHaveText('repo-app');
  });

  test('[P1] a failed clone shows git’s error', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubGit(page);
    state.clonePolls = 1;
    state.cloneEnd = 'failed';
    await page.goto('/');

    await (await fillClone(page, 'https://github.com/you/nope.git')).getByRole('button', { name: 'Clone and open' }).click();
    await expect(page.getByRole('main').getByRole('alert')).toHaveText(
      "fatal: repository 'https://github.com/you/nope.git/' not found"
    );
    expect(state.chosen).toEqual([]);
  });

  test('[P1] a refused URL shows the reason', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubGit(page);
    await page.goto('/');
    await (await fillClone(page, 'ftp://host/repo.git')).getByRole('button', { name: 'Clone and open' }).click();
    await expect(page.getByRole('main').getByRole('alert')).toHaveText('Only https, ssh or git@ URLs.');
  });

  test('[P1] a broad clone folder asks for a confirm, then retries with it', SKIP_NETWORK_MONITORING, async ({
    page,
  }) => {
    const state = await stubGit(page);
    await page.goto('/');

    const form = await fillClone(page, 'https://github.com/you/dev.git', '/home');
    await expect(form.getByRole('textbox', { name: 'Clone folder name' })).toHaveValue('dev');
    await form.getByRole('button', { name: 'Clone and open' }).click();

    const confirm = page.getByRole('alertdialog');
    await expect(confirm).toContainText('Clone into /home/dev?');
    await confirm.getByRole('button', { name: 'Clone anyway' }).click();
    await expect(page.getByTestId('clone-progress')).toBeVisible();
    expect(state.cloneRequests.map((r) => r.confirm_broad)).toEqual([false, true]);
  });

  test('[P0] opening a git repo asks for a branch; switch to a remote one', SKIP_NETWORK_MONITORING, async ({
    page,
  }) => {
    const state = await stubGit(page);
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Folder path' }).fill(REPO.path);
    await page.getByRole('button', { name: 'Open', exact: true }).click();

    const step = page.getByRole('dialog', { name: 'Choose a branch' });
    await expect(step).not.toContainText("Checked out the repo's default branch");
    await step.getByRole('radio', { name: 'origin/feature (remote)' }).check();
    await step.getByRole('button', { name: 'Switch to origin/feature' }).click();

    await expect(step).toHaveCount(0);
    await expect(page.getByTestId('current-branch')).toHaveText('feature');
    await expect(page.getByTestId('project-notice')).toContainText('Agents will use feature.');
    expect(state.changes).toEqual([{ name: 'origin/feature', create: false, confirm_running: false }]);
  });

  test('[P1] a folder inside a repo says which repo it belongs to', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubGit(page);
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/mono/packages/app`);
    await page.getByRole('button', { name: 'Open', exact: true }).click();

    const step = page.getByRole('dialog', { name: 'Choose a branch' });
    await expect(step).toContainText(`This folder is inside the git repo at ${HOME}/code/mono.`);
    await expect(page.getByTestId('create-repo')).toHaveCount(0);
  });

  test('[P0] the header branch label opens the branch step; create a branch', SKIP_NETWORK_MONITORING, async ({
    page,
  }) => {
    const state = await stubGit(page, { current: REPO });
    await page.goto('/');

    await page.getByTestId('current-branch').click();
    const step = page.getByRole('dialog', { name: 'Choose a branch' });
    await step.getByRole('textbox', { name: 'New branch name' }).fill('feature/x');
    await step.getByRole('button', { name: 'Create branch' }).click();

    await expect(page.getByTestId('current-branch')).toHaveText('feature/x');
    expect(state.changes).toEqual([{ name: 'feature/x', create: true, confirm_running: false }]);
  });

  test('[P1] a detached HEAD shows as no branch', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubGit(page, { current: { ...REPO, branch: 'HEAD' } });
    await page.goto('/');

    await expect(page.getByTestId('current-branch')).toHaveText('No branch (detached)');
    await page.getByTestId('current-branch').click();
    const step = page.getByRole('dialog', { name: 'Choose a branch' });
    await expect(step.getByTestId('branch-step-current')).toHaveText('No branch (detached)');
    await step.getByRole('radio', { name: 'dev' }).check();
    await step.getByRole('button', { name: 'Switch to dev' }).click();
    await expect(page.getByTestId('current-branch')).toHaveText('dev');
  });

  test('[P0] uncommitted changes block switch and create, not keep', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubGit(page, { current: REPO, dirty: true });
    await page.goto('/');

    await page.getByTestId('current-branch').click();
    const step = page.getByRole('dialog', { name: 'Choose a branch' });
    await expect(step).toContainText(
      'This folder has uncommitted changes. Commit or stash them in your terminal first.'
    );
    await step.getByRole('radio', { name: 'dev' }).check();
    await expect(step.getByRole('button', { name: 'Switch to dev' })).toBeDisabled();
    await step.getByRole('textbox', { name: 'New branch name' }).fill('x');
    await expect(step.getByRole('button', { name: 'Create branch' })).toBeDisabled();
    await step.getByRole('radio', { name: 'main' }).check();
    await step.getByRole('button', { name: 'Keep main' }).click();
    await expect(step).toHaveCount(0);
    expect(state.changes).toEqual([]);
  });

  test('[P0] a running run needs a confirm before a switch or create', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubGit(page, { current: REPO, running: true });
    await page.goto('/');

    await page.getByTestId('current-branch').click();
    const step = page.getByRole('dialog', { name: 'Choose a branch' });
    await step.getByRole('textbox', { name: 'New branch name' }).fill('feature/y');
    await step.getByRole('button', { name: 'Create branch' }).click();
    let confirm = step.getByRole('alertdialog');
    await expect(confirm).toContainText('Create the branch anyway?');
    await expect(confirm.getByRole('button', { name: 'Create anyway' })).toBeVisible();
    await confirm.getByRole('button', { name: 'Cancel' }).click();

    await step.getByRole('radio', { name: 'dev' }).check();
    await step.getByRole('button', { name: 'Switch to dev' }).click();
    confirm = step.getByRole('alertdialog');
    await expect(confirm).toContainText('A run is using this project');
    await expect(page.getByTestId('current-branch')).toHaveText('main');
    await confirm.getByRole('button', { name: 'Switch anyway' }).click();

    await expect(page.getByTestId('current-branch')).toHaveText('dev');
    expect(state.changes.map((c) => c.confirm_running)).toEqual([false, false, true]);
  });

  test('[P1] a new folder gets a git repo unless unchecked', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubGit(page);
    await page.goto('/');

    await expect(page.getByText('Creates a git repo in the new folder (no commit). Uncheck to skip.')).toBeVisible();
    await expect(page.getByRole('checkbox', { name: /Create a git repo/ })).toBeChecked();
    await page.getByRole('textbox', { name: 'Create it in' }).fill(`${HOME}/code`);
    await page.getByRole('textbox', { name: 'New folder name' }).fill('fresh');
    await page.getByRole('button', { name: 'Create and open' }).click();

    await expect(page.getByTestId('current-branch')).toHaveText('main');
    expect(state.createdWithInit).toEqual([true]);
  });

  test('[P1] a new folder whose git init failed is still opened, and says why', SKIP_NETWORK_MONITORING, async ({
    page,
  }) => {
    await stubGit(page, {
      createReply: { git_error: "The folder was created, but no git repo was made: Git isn't available." },
    });
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Create it in' }).fill(`${HOME}/code`);
    await page.getByRole('textbox', { name: 'New folder name' }).fill('fresh');
    await page.getByRole('button', { name: 'Create and open' }).click();

    await expect(page.getByTestId('current-project')).toHaveText('fresh');
    await expect(page.getByTestId('project-notice')).toContainText('no git repo was made');
  });

  test('[P1] a new folder already in a repo gets a notice, not a repo', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubGit(page, {
      createReply: { notice: `No new repo: this folder is already in the git repo at ${HOME}/code/mono.` },
    });
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Create it in' }).fill(`${HOME}/code/mono`);
    await page.getByRole('textbox', { name: 'New folder name' }).fill('pkg');
    await page.getByRole('button', { name: 'Create and open' }).click();

    await expect(page.getByTestId('project-notice')).toContainText(
      `No new repo: this folder is already in the git repo at ${HOME}/code/mono.`
    );
  });

  test('[P1] opening a folder that is not a repo offers to make one', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubGit(page);
    await page.goto('/');
    await page.getByRole('textbox', { name: 'Folder path' }).fill(`${HOME}/code/plain`);
    await page.getByRole('button', { name: 'Open', exact: true }).click();

    const offer = page.getByRole('dialog', { name: 'Create a git repo' });
    await expect(offer).toContainText('No commit is made.');
    await offer.getByRole('button', { name: 'Create a git repo here' }).click();

    await expect(offer).toHaveCount(0);
    await expect(page.getByTestId('current-branch')).toHaveText('main');
    expect(state.inits).toBe(1);
  });

  test('[P1] the header offers a repo for a folder that is not one', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const state = await stubGit(page, {
      current: { path: `${HOME}/code/plain`, name: 'plain', branch: null, repo_root: null },
    });
    await page.goto('/');

    await page.getByTestId('create-repo').click();
    const offer = page.getByRole('dialog', { name: 'Create a git repo' });
    await offer.getByRole('button', { name: 'Create a git repo here' }).click();

    await expect(offer).toHaveCount(0);
    await expect(page.getByTestId('current-branch')).toHaveText('main');
    await expect(page.getByTestId('create-repo')).toHaveCount(0);
    expect(state.inits).toBe(1);
  });

  test('[P2] test mode shows a banner', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await stubGit(page, { allowFileUrls: true });
    await page.goto('/');
    await expect(page.getByText('Test mode: file:// clone URLs are allowed.')).toBeVisible();
  });
});
