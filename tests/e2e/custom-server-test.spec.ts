import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';
import { mcpNode as liveMcpNode, startRun, view } from '../support/live-run';

// Story 4.5: every MCP row in Pre-Flight shows its source as text --
// "existing: your server", "existing: found online, not installed",
// "official: <Title>'s own server" or "custom: built with FastMCP" -- and
// the run labels each server an agent uses, existing or custom.
// Story 4.6: "Test it" on a custom row, collapsed by default: try a tool
// (a form from its params; a tool that can make changes asks once more;
// the result is plain text), or copy the MCP Inspector command. Every
// backend call is mocked with page.route(): no real server or API.

const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
const KEY = 'SENTINEL-e2e-try-key';

function mcpNode(node_id: string, source_ref: string) {
  return { node_id, topic: 'notes', source: 'mcp', source_ref, neighbors: [], required: true, status: null, telemetry: null, live_stream: null, checkpoint_ref: null };
}

const plan = {
  plan_id: 'plan-46',
  intent: 'save my notes to Evernote',
  agents: [
    {
      node_id: 'main',
      parent_id: null,
      responsibility: 'Save notes',
      depends_on: [],
      nodes: [mcpNode('mine', 'github'), mcpNode('found', 'com.example/mcp'), mcpNode('slack', 'com.slack/mcp'), mcpNode('notes', 'custom-evernote')],
      flight_path: ['mine', 'found', 'slack', 'notes'],
      estimated_tokens: 1000,
      estimated_duration_seconds: 4,
      estimated_cost_usd: 0.002,
    },
  ],
  aggregate_estimated_tokens: 1000,
  aggregate_estimated_duration_seconds: 4,
  aggregate_estimated_cost_usd: 0.002,
};

const base = { agent_id: 'main', kind: 'mcp', sensitive: false, outside_project: false, unnamed: false, required: true, saved_grant: false };
const COMMAND =
  'cd /home/dev/.claude-wrapper/servers/plan46/custom-evernote && npx @modelcontextprotocol/inspector -e CUSTOM_API_KEY="$CUSTOM_API_KEY" -- /app/backend/.venv/bin/python -I server.py';

const rows = [
  { ...base, node_id: 'mine', target: 'github', pre_approved: true, configured_server: true, source_label: 'existing: your server', scope: 'user', status: 'available', tools: [] },
  {
    ...base, node_id: 'found', target: 'com.example/mcp', pre_approved: false, found_server: true,
    source_label: 'existing: found online, not installed', scope: 'run', official: 'example.com',
    official_line: 'official · hosted by example.com — not on the reviewed list', setup_needs: [], tools: [],
  },
  {
    ...base, node_id: 'slack', target: 'com.slack/mcp', pre_approved: true, found_server: true, recommended: true,
    source_label: "official: Slack's own server", scope: 'run', official: 'slack.com',
    official_line: "official · Slack's server at mcp.slack.com", setup_needs: [], tools: [],
  },
  {
    ...base, node_id: 'notes', target: 'custom-evernote', pre_approved: false, custom_server: true,
    source_label: 'custom: built with FastMCP', source_detail: 'calls api.evernote.com', scope: 'run',
    host: 'api.evernote.com', capability: 'notes', reason: 'Saves the notes.',
    key_note: "You'll be asked for an Evernote API key when the agent needs it",
    setup_needs: [{ name: 'CUSTOM_API_KEY', description: 'Your Evernote API key.', kind: 'env' }],
    tools: [
      { name: 'get_note', description: 'Get a note.', can_make_changes: false },
      { name: 'create_note', description: 'Create a note.', can_make_changes: true },
    ],
    try_tools: [
      {
        name: 'get_note', description: 'Get a note.', method: 'GET', can_make_changes: false,
        params: [
          { name: 'note_id', type: 'string', location: 'path', required: true, description: 'Its id' },
          { name: 'limit', type: 'integer', location: 'query', required: false, description: '' },
        ],
      },
      {
        name: 'create_note', description: 'Create a note.', method: 'POST', can_make_changes: true,
        params: [{ name: 'title', type: 'string', location: 'body', required: true, description: '' }],
      },
    ],
    inspector: {
      folder: '/home/dev/.claude-wrapper/servers/plan46/custom-evernote',
      python: '/app/backend/.venv/bin/python',
      command: COMMAND,
      notes: [
        'The MCP Inspector needs Node.js (it runs with npx).',
        'This server needs its API key: export CUSTOM_API_KEY in that shell first (e.g. read -s CUSTOM_API_KEY && export CUSTOM_API_KEY); the command passes it to the server with -e.',
      ],
    },
  },
];

type Reply = { status: number; body: unknown };

async function open(page: Page, tries: unknown[], reply: (body: Record<string, unknown>) => Reply) {
  await page.addInitScript(() => {
    const copied: string[] = [];
    (window as unknown as { __copied: string[] }).__copied = copied;
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async (text: string) => void copied.push(text) },
    });
  });
  await page.route('**/api/meta-planner/decompose', (route: Route) => route.fulfill(json(plan)));
  await page.route('**/api/preflight/checklist', (route: Route) =>
    route.fulfill(json({ agents: [{ agent_id: 'main', items: rows }], registry_notes: [], custom_servers: [] })),
  );
  await page.route('**/api/preflight/found-tools', (route: Route) =>
    route.fulfill(json({ status: 'listed', tools: [], tools_truncated: false, reason: null })),
  );
  await page.route('**/api/preflight/custom-try', (route: Route) => {
    const sent = route.request().postDataJSON() as Record<string, unknown>;
    tries.push(sent);
    const { status, body } = reply(sent);
    return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
  });
  await page.goto('/');
  await page.getByLabel('Describe the task you want to get done').fill(plan.intent);
  await page.getByRole('button', { name: 'Decompose task' }).click();
  await page.getByRole('button', { name: 'Review access', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Review access before this run starts' });
  await expect(dialog).toBeVisible();
  return dialog;
}

const ok = (text: string) => () => ({ status: 200, body: { ok: true, text } });

test.describe('Pre-Flight: every server kind approved alike, and a custom one tested first', () => {
  test('[P0] each MCP row shows its source as text, and only the default tick differs', async ({ page }) => {
    const dialog = await open(page, [], ok(''));

    await expect(dialog.getByTestId('mcp-source-label')).toHaveText([
      'existing: your server (user scope)',
      'existing: found online, not installed',
      "official: Slack's own server",
      'custom: built with FastMCP · calls api.evernote.com',
    ]);
    await expect(dialog.getByRole('checkbox', { name: /^github/ })).toBeChecked();
    await expect(dialog.getByRole('checkbox', { name: /^com\.example\/mcp/ })).not.toBeChecked();
    await expect(dialog.getByRole('checkbox', { name: /^com\.slack\/mcp/ })).toBeChecked();
    const custom = dialog.getByRole('checkbox', { name: /custom-evernote/ });
    await expect(custom).not.toBeChecked();
    await custom.check();
    await expect(custom).toBeChecked();
  });

  test('[P0] Test it is collapsed; trying a read tool sends one request on Run and shows plain text', async ({ page }) => {
    const tries: unknown[] = [];
    const dialog = await open(page, tries, ok('<b>not bold</b>\n{"id": "a/b"}'));
    const panel = dialog.getByTestId('custom-server-test');

    await expect(panel).not.toHaveAttribute('open', /.*/);
    await panel.getByText('Test it', { exact: true }).click();
    await expect(panel.getByTestId('custom-try-note')).toHaveText(
      'This makes a real request to api.evernote.com when you press Run it.',
    );
    await expect(panel.getByTestId('custom-try-request')).toHaveText('GET on api.evernote.com');
    const key = panel.getByLabel('API key');
    await expect(key).toHaveAttribute('type', 'password');

    await log.step('No key: it asks for one, and nothing is sent');
    await panel.getByLabel('note_id').fill('a/b');
    await panel.getByRole('button', { name: 'Run it' }).click();
    await expect(panel.getByRole('alert')).toHaveText('Enter its API key first: it is used for this call only.');
    expect(tries).toEqual([]);

    await log.step('A number that isn\'t one is named, and nothing is sent');
    await key.fill(KEY);
    await panel.getByLabel('limit').fill('3.5');
    await panel.getByRole('button', { name: 'Run it' }).click();
    await expect(panel.getByRole('alert')).toHaveText('limit: must be an integer');
    expect(tries).toEqual([]);

    await log.step('With the key: one request, the result as text');
    await panel.getByLabel('limit').fill('3');
    await panel.getByRole('button', { name: 'Run it' }).click();
    const result = panel.getByTestId('custom-try-result');
    await expect(result).toHaveText('<b>not bold</b>\n{"id": "a/b"}');
    await expect(result.locator('b')).toHaveCount(0);
    expect(tries).toEqual([
      { plan_id: 'plan-46', server: 'custom-evernote', tool: 'get_note', arguments: { note_id: 'a/b', limit: 3 }, key: KEY },
    ]);
    // The key is never shown on the page.
    await expect(dialog).not.toContainText(KEY);
    // Trying it doesn't tick it.
    await expect(dialog.getByRole('checkbox', { name: /custom-evernote/ })).not.toBeChecked();
  });

  test('[P0] a tool that can make changes asks for a second confirm before the call', async ({ page }) => {
    const tries: unknown[] = [];
    const dialog = await open(page, tries, ok('{"created": true}'));
    const panel = dialog.getByTestId('custom-server-test');
    await panel.getByText('Test it', { exact: true }).click();

    await panel.getByLabel('Tool', { exact: true }).selectOption('create_note');
    await expect(panel.getByTestId('custom-try-request')).toHaveText('POST on api.evernote.com · can make changes');
    await panel.getByLabel('API key').fill(KEY);
    await panel.getByLabel('title').fill('Hi');
    await panel.getByRole('button', { name: 'Run it' }).click();
    const confirm = panel.getByTestId('custom-try-confirm');
    await expect(confirm).toContainText('create_note can make changes on api.evernote.com. Run it anyway?');
    expect(tries).toEqual([]);

    await log.step('Cancel sends nothing');
    await confirm.getByRole('button', { name: 'Cancel' }).click();
    await expect(confirm).toHaveCount(0);
    expect(tries).toEqual([]);

    await log.step('Confirmed: one call');
    await panel.getByRole('button', { name: 'Run it' }).click();
    await panel.getByRole('button', { name: 'Yes, run it' }).click();
    await expect(panel.getByTestId('custom-try-result')).toHaveText('{"created": true}');
    expect(tries).toEqual([{ plan_id: 'plan-46', server: 'custom-evernote', tool: 'create_note', arguments: { title: 'Hi' }, key: KEY }]);
  });

  test('[P1] a refused try shows which field, and an error result says so', { annotation: [{ type: 'skipNetworkMonitoring' }] }, async ({ page }) => {
    const tries: unknown[] = [];
    const dialog = await open(page, tries, (sent) =>
      (sent.arguments as Record<string, unknown>).note_id === 'bad'
        ? { status: 400, body: { error_code: 'preflight.invalid_try', message: 'note_id: required', node_id: null } }
        : { status: 200, body: { ok: false, text: 'The API answered HTTP 401: bad key [hidden]' } },
    );
    const panel = dialog.getByTestId('custom-server-test');
    await panel.getByText('Test it', { exact: true }).click();
    await panel.getByLabel('API key').fill(KEY);

    await log.step('A missing required input is caught before sending');
    await panel.getByRole('button', { name: 'Run it' }).click();
    await expect(panel.getByRole('alert')).toHaveText('note_id: required');
    expect(tries).toEqual([]);

    await panel.getByLabel('note_id').fill('bad');
    await panel.getByRole('button', { name: 'Run it' }).click();
    await expect(panel.getByRole('alert')).toHaveText('note_id: required');
    await panel.getByLabel('note_id').fill('1');
    await panel.getByRole('button', { name: 'Run it' }).click();
    await expect(panel.getByText('It returned an error')).toBeVisible();
    await expect(panel.getByTestId('custom-try-result')).toHaveText('The API answered HTTP 401: bad key [hidden]');
  });

  test('[P0] the MCP Inspector command can be copied, with the Node and key notes', async ({ page }) => {
    const tries: unknown[] = [];
    const dialog = await open(page, tries, ok(''));
    const panel = dialog.getByTestId('custom-server-test');
    await panel.getByText('Test it', { exact: true }).click();

    await expect(panel.getByTestId('custom-inspector-command')).toHaveValue(COMMAND);
    await expect(panel.getByTestId('custom-inspector-note')).toHaveText([
      'The MCP Inspector needs Node.js (it runs with npx).',
      /export CUSTOM_API_KEY in that shell first/,
    ]);
    await panel.getByRole('button', { name: 'Copy' }).click();
    await expect(panel.getByRole('button', { name: 'Copied' })).toBeVisible();
    expect(await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied)).toEqual([COMMAND]);
    // Copying runs nothing.
    expect(tries).toEqual([]);
  });
});

test.describe('Run: the servers an agent uses are labelled', () => {
  test('[P0] the task list and the canvas label each kind: existing, found, official, custom', async ({ page }) => {
    const as = (server: string, fields: Record<string, unknown>) => {
      const n = liveMcpNode(server);
      return { ...n, mcp_server: { ...n.mcp_server, scope: 'run', ...fields } };
    };
    const nodes = [
      liveMcpNode('github'),
      as('com.other/notes', { origin: 'registry', official: 'other.com', listed: false }),
      as('com.slack/mcp', { origin: 'registry', official: 'slack.com', listed: true }),
      as('custom-evernote', { origin: 'custom' }),
    ];
    await startRun(page, view({ main: 'executing' }, 'executing', { main: { nodes } }));

    const line =
      'MCP: github (existing), com.other/notes (found), com.slack/mcp (official), custom-evernote (custom)';
    await expect(page.getByTestId('run-agent-main').getByTestId('agent-servers')).toHaveText(line);
    await expect(page.getByTestId('run-agent-api-worker').getByTestId('agent-servers')).toHaveCount(0);
    await page.getByRole('button', { name: 'canvas', exact: true }).click();
    await expect(page.getByTestId('card-main').getByTestId('card-mcp')).toHaveText(line);
  });
});
