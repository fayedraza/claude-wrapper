import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';
import { json, mcpNode, startRun, view } from '../support/live-run';

// Story 4.2: revoking an MCP server mid-run cuts off every agent using it.
// From the run view: Revoke on a server in use, after a confirmation. From
// the Permission Manager: revoking a grant for it, which says first how many
// agents of the running run it cuts off. Every backend call is mocked with
// page.route() and the live updates are pushed by the test: no real Claude
// call, server or Redis.

const github = { nodes: [mcpNode('github')] };

const revocation = (source: 'run' | 'grant') => ({
  server: 'github',
  scope: 'user',
  at: '2026-12-23T10:00:05Z',
  stopped: ['main'],
  source,
});

// After the cut-off: main stopped through Stop's path, api-worker (which
// depends on it) cancelled, and the server shown revoked.
const afterRevoke = (source: 'run' | 'grant') => ({
  ...view({ main: 'cancelled', 'api-worker': 'cancelled', 'docs-worker': 'executing' }, 'executing', {
    main: { ...github, error: 'Stopped: you revoked github' },
    'api-worker': { ...github, error: 'Not run because you stopped main.' },
  }),
  revocations: [revocation(source)],
});

const row = (page: Page, id: string) => page.getByTestId(`run-agent-${id}`);

test.describe('Revoke a server mid-run', () => {
  test('[P0] the run view revokes a server in use after asking, and shows it crossed out', async ({ page }) => {
    const live = await startRun(
      page,
      view({ main: 'executing' }, 'executing', { main: github, 'api-worker': github }),
    );
    const revoked: string[] = [];
    await page.route('**/api/runs/run-1/servers/*/revoke', async (route: Route) => {
      revoked.push(new URL(route.request().url()).pathname);
      // Its scope, and JSON: only this app's page can send that.
      expect(route.request().postDataJSON()).toEqual({ scope: 'user' });
      expect(route.request().headers()['content-type']).toBe('application/json');
      await route.fulfill(
        json({
          run_id: 'run-1',
          server: 'github',
          revoked: true,
          message: 'Revoked github. Stopped 1 agent: main.',
          stopped: ['main'],
          cancelled: ['api-worker'],
        }),
      );
    });

    const servers = page.getByTestId('run-servers');
    await expect(servers.getByTestId('run-server-github')).toContainText('github (existing) · Used by main, api-worker');

    await log.step('Revoke asks first; Cancel changes nothing');
    await servers.getByRole('button', { name: 'Revoke github' }).click();
    const ask = servers.getByRole('group', { name: 'Revoke github?' });
    await expect(ask).toContainText('Cut off every agent using github in this run?');
    await expect(ask.getByRole('button', { name: 'Revoke github' })).toBeFocused();
    await ask.getByRole('button', { name: 'Cancel' }).click();
    await expect(ask).toHaveCount(0);
    expect(revoked).toEqual([]);

    await log.step('Confirm: the server is revoked for the run');
    await servers.getByRole('button', { name: 'Revoke github' }).click();
    await page.keyboard.press('Enter');
    await expect(servers).toContainText('Revoked github. Stopped 1 agent: main.');
    expect(revoked).toEqual(['/api/runs/run-1/servers/github/revoke']);

    await log.step('The live update shows the reason, the crossed-out server and the history');
    await live.send(afterRevoke('run'));
    await expect(row(page, 'main').getByTestId('agent-summary')).toHaveText('Stopped: you revoked github');
    await expect(row(page, 'api-worker').getByTestId('agent-summary')).toHaveText('Not run because you stopped main.');
    const line = row(page, 'main').getByTestId('agent-servers');
    await expect(line).toHaveText('MCP: github (existing, revoked)');
    await expect(line.locator('s')).toHaveText('github');
    await expect(servers.getByTestId('run-server-github').locator('s')).toHaveText('github');
    // Revoked already: no second Revoke.
    await expect(servers.getByRole('button', { name: 'Revoke github' })).toHaveCount(0);
    await expect(servers.getByTestId('revoke-history')).toContainText(/^github revoked at .+; stopped: main$/);

    await log.step('The canvas shows it the same way');
    await page.getByRole('button', { name: 'canvas', exact: true }).click();
    const card = page.getByTestId('card-main').getByTestId('card-mcp');
    await expect(card).toHaveText('MCP: github (existing, revoked)');
    await expect(card.locator('s')).toHaveText('github');
  });

  test('[P1] a revoke that changes nothing says why', async ({ page }) => {
    await startRun(page, view({ main: 'executing' }, 'executing', { main: github }));
    await page.route('**/api/runs/run-1/servers/*/revoke', (route: Route) =>
      route.fulfill(
        json({ run_id: 'run-1', server: 'github', revoked: false, message: 'This run has ended, so nothing was cut off.', stopped: [], cancelled: [] }),
      ),
    );
    const servers = page.getByTestId('run-servers');
    await servers.getByRole('button', { name: 'Revoke github' }).click();
    await servers.getByRole('group', { name: 'Revoke github?' }).getByRole('button', { name: 'Revoke github' }).click();
    await expect(servers).toContainText('This run has ended, so nothing was cut off.');
  });

  test('[P0] revoking a grant in the Permission Manager cuts it off in the running run', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing', { main: github }));
    const grant = { id: 'g1', kind: 'mcp', target: 'mcp__github__*', scope: 'local', exists: null };
    let grants = [grant];
    await page.route('**/api/permission-grants', (route: Route) => route.fulfill(json({ grants })));
    let checks = 0;
    await page.route('**/api/permission-grants/cut-offs', (route: Route) => {
      checks += 1;
      return route.fulfill(json(grants.length > 0 ? { agents: { g1: 1 }, without: { g1: 2 } } : { agents: {}, without: {} }));
    });
    await page.route('**/api/permission-grants/g1', async (route: Route) => {
      expect(route.request().method()).toBe('DELETE');
      grants = [];
      expect(route.request().headers()['content-type']).toBe('application/json');
      await route.fulfill(
        json({
          status: 'revoked',
          id: 'g1',
          cut_off: [{ run_id: 'run-1', server: 'github', revoked: true, message: 'Revoked github.', stopped: ['main'], cancelled: [] }],
        }),
      );
    });

    await page.getByRole('button', { name: 'Permissions' }).click();
    const drawer = page.getByRole('dialog');
    const target = drawer.getByText('mcp__github__*', { exact: true });
    await expect(target).toBeVisible();
    await expect(drawer.getByTestId('grant-cut-off')).toHaveText('Also cut off 1 agent in the running run.');
    await expect(drawer.getByTestId('grant-without')).toHaveText('2 more will run without it.');

    await log.step('Revoke checks the run again and asks first; Cancel keeps the grant');
    const opened = checks;
    await target.locator('xpath=..').getByRole('button', { name: 'Revoke' }).click();
    const ask = drawer.getByRole('group', { name: 'Revoke mcp__github__*?' });
    await expect(ask).toContainText('Cut off 1 agent in the running run?');
    expect(checks).toBe(opened + 1);
    await ask.getByRole('button', { name: 'Cancel' }).click();
    await expect(target).toBeVisible();

    await log.step('Confirm: the rule goes, and the note says what was cut off');
    await target.locator('xpath=..').getByRole('button', { name: 'Revoke' }).click();
    await ask.getByRole('button', { name: 'Revoke and cut off' }).click();
    await expect(drawer.getByTestId('cut-off-note')).toHaveText('Revoked, and cut off in the running run. Stopped: main.');
    await expect(target).toHaveCount(0);

    await log.step('The run shows it once the update arrives');
    await drawer.getByRole('button', { name: 'Close permissions' }).first().click();
    await live.send(afterRevoke('grant'));
    await expect(row(page, 'main').getByTestId('agent-summary')).toHaveText('Stopped: you revoked github');
    await expect(page.getByTestId('revoke-history')).toContainText(/^github revoked at .+ \(permission revoked\); stopped: main$/);
  });

  test('[P1] a project server with the same name as a revoked one stays live and revocable', async ({ page }) => {
    const project = {
      ...mcpNode('github'),
      node_id: 'mcp-github-project',
      mcp_server: { name: 'github', scope: 'project', tools: [], uses_credentials: false },
    };
    const both = { nodes: [mcpNode('github'), project] };
    const live = await startRun(page, view({ main: 'executing' }, 'executing', { main: both }));
    const sent: unknown[] = [];
    await page.route('**/api/runs/run-1/servers/*/revoke', async (route: Route) => {
      sent.push(route.request().postDataJSON());
      await route.fulfill(
        json({ run_id: 'run-1', server: 'github', revoked: true, message: 'Revoked github.', stopped: [], cancelled: [] }),
      );
    });
    const servers = page.getByTestId('run-servers');

    await servers.getByRole('button', { name: 'Revoke github (user scope)' }).click();
    await servers.getByRole('group', { name: 'Revoke github (user scope)?' }).getByRole('button', { name: 'Revoke github (user scope)' }).click();
    expect(sent).toEqual([{ scope: 'user' }]);

    await live.send({
      ...view({ main: 'executing' }, 'executing', { main: both }),
      revocations: [{ ...revocation('run'), stopped: [] }],
    });
    await expect(row(page, 'main').getByTestId('agent-servers')).toHaveText(
      'MCP: github (existing, user scope, revoked), github (existing, project scope)',
    );
    await expect(row(page, 'main').getByTestId('agent-servers').locator('s')).toHaveCount(1);
    // The project one can still be revoked on its own.
    await expect(servers.getByRole('button', { name: 'Revoke github (project scope)' })).toBeVisible();
    await expect(servers.getByRole('button', { name: 'Revoke github (user scope)' })).toHaveCount(0);
  });
});
