import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';
import { json, startRun, view } from '../support/live-run';

// Story 4.3f: a company's own hosted server that signs you in pauses the
// agent in the setup drawer when it first needs it. oauth: a "Sign in to
// <Title>" link that opens this app's own sign-in link in a new tab, and the
// run goes on by itself. oauth-client: the app's client ID (and optional
// secret) in password fields, with the redirect URL to add (copyable), then
// the same sign-in link. token: a personal token in a password field. Every
// backend call is mocked with page.route() and the fake live stream; no real
// Claude call, company or MCP server.

const SERVER = 'com.slack/mcp';
const REDIRECT = 'http://localhost:8000/api/oauth/callback';
const LINK = 'http://localhost:8000/api/oauth/sign-in/flow-abc';

const base = {
  server: SERVER,
  scope: 'run',
  repo_url: null,
  website_url: 'https://slack.com',
  error: null,
  title: 'Slack',
  signup_url: 'https://slack.com',
  docs_url: null,
  sign_in_url: null,
  redirect_uri: null,
};

const clientNeeds = [
  { name: 'client_id', description: "Your app's client ID", kind: 'env', optional: false },
  { name: 'client_secret', description: 'Its client secret, if it has one (leave empty if not)', kind: 'env', optional: true },
];

function waiting(setup: Record<string, unknown>) {
  return view({ main: 'waiting_input' }, 'executing', { main: { setup: { ...base, ...setup } } });
}

const drawer = (page: Page) => page.getByRole('dialog', { name: 'main' });

async function recordSetup(page: Page) {
  const sent: unknown[] = [];
  await page.route('**/api/runs/run-1/agents/main/setup', (route: Route) => {
    sent.push(route.request().postDataJSON());
    return route.fulfill(json(view({ main: 'executing' }, 'executing')));
  });
  return sent;
}

test.describe('Signing in during the run', () => {
  test('[P0] oauth: a sign-in link that opens in a new tab, and the run goes on by itself', async ({ page }) => {
    const sent = await recordSetup(page);
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));

    await log.step('Before the link is known, it says so');
    await live.send(waiting({ kind: 'oauth', title: 'Notion', needs: [] }));
    const dialog = drawer(page);
    await expect(dialog).toHaveAttribute('data-framing', 'setup');
    await expect(dialog.getByTestId('setup-intro')).toContainText('Sign in to Notion so this agent can use it.');
    await expect(dialog.getByRole('status')).toHaveText('Getting the sign-in link…');
    await expect(dialog.getByRole('button', { name: 'Continue', exact: true })).toHaveCount(0);
    await expect(dialog.locator('input')).toHaveCount(0);

    await log.step('The link opens this app’s own sign-in link, without the opener');
    await live.send(waiting({ kind: 'oauth', title: 'Notion', needs: [], sign_in_url: LINK }));
    const link = dialog.getByTestId('setup-sign-in');
    await expect(link).toHaveText('Sign in to Notion');
    await expect(link).toHaveAttribute('href', LINK);
    await expect(link).toHaveAttribute('target', '_blank');
    await expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    await expect(page.getByTestId('run-agent-main').getByTestId('agent-summary')).toHaveText('Needs setup: sign in to Notion');

    await log.step('Signed in: the agent goes on, with nothing sent from the page');
    await live.send(view({ main: 'executing' }, 'executing'));
    await expect(dialog).not.toHaveAttribute('data-framing', 'setup');
    expect(sent).toEqual([]);
  });

  test('[P0] oauth: a sign-in link that is not this app’s own or https is never shown', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(waiting({ kind: 'oauth', needs: [], sign_in_url: 'javascript:alert(1)' }));

    await expect(drawer(page).getByTestId('setup-sign-in')).toHaveCount(0);
    await expect(drawer(page).getByRole('status')).toHaveText('Getting the sign-in link…');
  });

  test('[P0] oauth-client: asks for the client ID, shows the redirect URL to copy, then the sign-in', async ({ page, context }) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    const sent = await recordSetup(page);
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));

    await live.send(waiting({ kind: 'oauth-client', needs: clientNeeds, redirect_uri: REDIRECT }));
    const dialog = drawer(page);
    await expect(dialog.getByTestId('setup-intro')).toContainText('Create a Slack app, add the redirect URL below to it');
    await expect(dialog.getByTestId('setup-signup')).toContainText('No account? Sign up at https://slack.com');
    const redirect = dialog.getByTestId('setup-redirect-uri');
    await expect(redirect.locator('code')).toHaveText(REDIRECT);
    await redirect.getByRole('button', { name: 'Copy' }).click();
    await expect(redirect.getByRole('button', { name: 'Copied' })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(REDIRECT);

    const id = dialog.getByLabel('client_id', { exact: true });
    const secret = dialog.getByLabel('client_secret (optional)');
    await expect(id).toHaveAttribute('type', 'password');
    await expect(secret).toHaveAttribute('type', 'password');
    await expect(secret).toHaveAttribute('aria-required', 'false');

    await log.step('The client ID is required; the secret is not');
    await dialog.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect(dialog.getByRole('alert')).toHaveText('Fill in the required fields, or continue without this server.');
    expect(sent).toEqual([]);
    await id.fill('slack-app-1');
    await dialog.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect.poll(() => sent).toEqual([
      { server: SERVER, scope: 'run', values: { client_id: 'slack-app-1', client_secret: '' } },
    ]);

    await log.step('Then the sign-in link, with the redirect URL still shown');
    await live.send(waiting({ kind: 'oauth-client', needs: [], redirect_uri: REDIRECT, sign_in_url: LINK }));
    await expect(dialog.getByTestId('setup-sign-in')).toHaveText('Sign in to Slack');
    await expect(dialog.getByTestId('setup-redirect-uri').locator('code')).toHaveText(REDIRECT);
    await expect(dialog.locator('input')).toHaveCount(0);
  });

  test('[P0] oauth-client: a refused sign-in asks for the client ID again with why', async ({ page }) => {
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(waiting({ kind: 'oauth-client', needs: clientNeeds, redirect_uri: REDIRECT }));
    await drawer(page).getByLabel('client_id', { exact: true }).fill('typed');

    await live.send(
      waiting({
        kind: 'oauth-client',
        needs: clientNeeds,
        redirect_uri: REDIRECT,
        error: "Slack didn't complete the sign-in (access_denied)",
      }),
    );

    await expect(drawer(page).getByTestId('setup-error')).toHaveText("Slack didn't complete the sign-in (access_denied)");
    await expect(drawer(page).getByLabel('client_id', { exact: true })).toHaveValue('');
  });

  test('[P0] token: a password field, sent once; a rejected token asks again', async ({ page }) => {
    const sent = await recordSetup(page);
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    const tokenNeed = [{ name: 'token', description: 'Your personal access token', kind: 'header', optional: false }];

    // No token page on the list: only the sign-up line, once.
    await live.send(waiting({ kind: 'token', title: 'GitHub', needs: tokenNeed, docs_url: null, signup_url: 'https://github.com' }));
    const dialog = drawer(page);
    await expect(dialog.getByTestId('setup-intro')).toContainText('Create a GitHub token, then paste it here.');
    await expect(dialog.getByTestId('setup-intro')).toContainText('Authorization: Bearer');
    await expect(dialog.getByRole('link', { name: 'https://github.com' })).toHaveCount(1);
    await expect(dialog.getByRole('link', { name: 'https://github.com' })).toHaveAttribute('rel', 'noopener noreferrer');
    await expect(dialog.getByText('Where to create it')).toHaveCount(0);
    const field = dialog.getByLabel('token', { exact: true });
    await expect(field).toHaveAttribute('type', 'password');
    await expect(field).toBeFocused();
    await expect(page.getByTestId('run-agent-main').getByTestId('agent-summary')).toHaveText(
      'Needs setup: GitHub needs a token from you',
    );

    await field.fill('ghp-test-value');
    await dialog.getByRole('button', { name: 'Continue', exact: true }).click();
    await expect.poll(() => sent).toEqual([{ server: SERVER, scope: 'run', values: { token: 'ghp-test-value' } }]);

    await live.send(
      waiting({ kind: 'token', title: 'GitHub', needs: tokenNeed, error: 'That token was rejected: the server answered HTTP 401 (check its credentials)' }),
    );
    await expect(dialog.getByTestId('setup-error')).toHaveText(
      'That token was rejected: the server answered HTTP 401 (check its credentials)',
    );
    await expect(dialog.getByLabel('token', { exact: true })).toHaveValue('');
  });

  test('[P1] continue without it during a sign-in skips the server', async ({ page }) => {
    const sent = await recordSetup(page);
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(waiting({ kind: 'oauth', needs: [], sign_in_url: LINK }));

    await drawer(page).getByRole('button', { name: 'Continue without this server' }).click();

    await expect.poll(() => sent).toEqual([{ server: SERVER, scope: 'run', skip: true }]);
  });
});

test.describe('Keeping a server that signs you in', () => {
  test('[P1] the keep preview is the URL only, and says Claude Code will ask you to sign in', async ({ page }) => {
    const places = [
      { place: 'project', label: 'This project, shared (.mcp.json)', note: 'Committed with the project; anyone who opens it can start this server.' },
      { place: 'local', label: 'Just me (local)', note: 'Saved in ~/.claude.json for this project only.' },
    ];
    const offer = {
      server: SERVER,
      scope: 'run',
      config_name: 'slack',
      agents: ['main'],
      state: 'offered',
      kept_place: null,
      message: 'Keep slack in your Claude Code config',
      needs: [],
      env_notes: [],
    };
    const node = {
      node_id: 'chat',
      topic: 'Slack',
      source: 'mcp',
      source_ref: SERVER,
      neighbors: [],
      required: true,
      mcp_server: { name: SERVER, scope: 'run', tools: [], uses_credentials: false, origin: 'registry' },
      status: null,
      telemetry: null,
      live_stream: null,
      checkpoint_ref: null,
    };
    await page.route('**/api/runs/run-1/keep-offers', (route: Route) =>
      route.fulfill(json({ offers: [offer], places, hold_minutes: 30 })),
    );
    await page.route('**/api/runs/run-1/keep-offers/**/preview', (route: Route) =>
      route.fulfill(
        json({
          server: SERVER,
          scope: 'run',
          config_name: 'slack',
          place: 'project',
          label: 'This project, shared (.mcp.json)',
          note: 'Committed with the project; anyone who opens it can start this server.',
          file: '.mcp.json',
          preview: JSON.stringify({ mcpServers: { slack: { type: 'http', url: 'https://mcp.slack.com/mcp' } } }, null, 2),
          settings_preview: JSON.stringify({ enabledMcpjsonServers: ['slack'] }, null, 2),
          needs_values: [],
          env_notes: [],
          method: 'file',
          method_note: null,
          backup_note: null,
          warnings: [],
          hold_minutes: 30,
          sign_in_note: 'Claude Code will ask you to sign in.',
          expected_hash: 'hash-project',
        }),
      ),
    );
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(
      view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed', { main: { nodes: [node] } }),
      { end: true },
    );

    await page.getByTestId('keep-offer-run').getByRole('button', { name: 'Keep slack' }).click();
    const keep = page.getByRole('dialog', { name: 'Keep slack in your Claude Code config' });
    await keep.getByLabel('This project, shared (.mcp.json)').check();
    await expect(keep.getByTestId('keep-preview')).toContainText('"url": "https://mcp.slack.com/mcp"');
    await expect(keep.getByTestId('keep-preview')).not.toContainText('Authorization');
    await expect(keep.getByTestId('keep-note').filter({ hasText: 'Claude Code will ask you to sign in.' })).toBeVisible();
  });
});
