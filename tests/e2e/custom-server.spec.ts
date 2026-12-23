import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';

// Story 4.4: a custom MCP server the app built with FastMCP for a service
// with no official server. Pre-Flight shows it unticked, labelled
// "custom: built with FastMCP · calls <host>", with its tools ("can make
// changes" flags), the key it will ask for during the run, and "View spec"
// (the validated spec.json, read only). When one of your servers falls
// short, the row says why it was passed over, and your server stays
// tickable. With "Build custom servers" off, the placeholder says so. Every
// backend call is mocked with page.route(): no real Claude call, server or
// company endpoint.

const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

function mcpNode(node_id: string, source_ref: string) {
  return {
    node_id,
    topic: 'notes',
    source: 'mcp',
    source_ref,
    neighbors: [],
    required: true,
    status: null,
    telemetry: null,
    live_stream: null,
    checkpoint_ref: null,
  };
}

const plan = {
  plan_id: 'plan-44',
  intent: 'save my notes to Evernote and list the CI runs',
  agents: [
    {
      node_id: 'main',
      parent_id: null,
      responsibility: 'Save and list',
      depends_on: [],
      nodes: [mcpNode('notes', 'custom-evernote'), mcpNode('ci', 'github'), mcpNode('ci-custom', 'custom-github')],
      flight_path: ['notes', 'ci', 'ci-custom'],
      estimated_tokens: 1000,
      estimated_duration_seconds: 4,
      estimated_cost_usd: 0.002,
    },
  ],
  aggregate_estimated_tokens: 1000,
  aggregate_estimated_duration_seconds: 4,
  aggregate_estimated_cost_usd: 0.002,
};

const SPEC_TEXT = `{
  "base_url": "https://api.evernote.com/v1",
  "docs_url": "https://dev.evernote.com/doc",
  "auth": {
    "kind": "header",
    "name": "Authorization",
    "prefix": "Bearer ",
    "how_to_get": "Create a developer token in your account settings.",
    "signup_url": "https://dev.evernote.com"
  },
  "tools": []
}
`;

function customRow(node_id: string, target: string, host: string, more: Record<string, unknown> = {}) {
  return {
    agent_id: 'main',
    node_id,
    kind: 'mcp',
    target,
    sensitive: false,
    outside_project: false,
    unnamed: false,
    required: true,
    saved_grant: false,
    pre_approved: false,
    custom_server: true,
    found_server: false,
    configured_server: false,
    source_label: 'custom: built with FastMCP',
    source_detail: `calls ${host}`,
    scope: 'run',
    capability: 'notes',
    reason: 'Saves the notes.',
    recommendation: 'Evernote has no official MCP server, so this app built a custom one for its API with FastMCP.',
    host,
    tools: [
      { name: 'search_notes', description: 'Search notes.', can_make_changes: false },
      { name: 'create_note', description: 'Create a note.', can_make_changes: true },
    ],
    setup_needs: [{ name: 'CUSTOM_API_KEY', description: 'Your Evernote API key.', kind: 'env' }],
    uses_credentials: true,
    key_note: "You'll be asked for an Evernote API key when the agent needs it",
    how_to_get: 'Create a developer token in your account settings.',
    signup_url: 'https://dev.evernote.com',
    blocked_by_policy: false,
    falls_short: null,
    ...more,
  };
}

const evernote = customRow('notes', 'custom-evernote', 'api.evernote.com');
const githubCustom = customRow('ci-custom', 'custom-github', 'api.github.com', {
  capability: 'ci',
  recommendation: "Your github server has no list workflow runs, so this app built a custom one for GitHub's API with FastMCP.",
  falls_short: 'Your github server was passed over: it has no list workflow runs',
  key_note: null,
  how_to_get: null,
  signup_url: null,
  setup_needs: [],
  uses_credentials: false,
  tools: [{ name: 'list_workflow_runs', description: 'List runs.', can_make_changes: false }],
});
const github = {
  agent_id: 'main',
  node_id: 'ci',
  kind: 'mcp',
  target: 'github',
  sensitive: false,
  outside_project: false,
  unnamed: false,
  required: true,
  saved_grant: false,
  pre_approved: true,
  configured_server: true,
  source_label: 'existing: your server',
  scope: 'user',
  status: 'available',
  tools: [{ name: 'search_issues', description: 'Search issues.', can_make_changes: false }],
  uses_credentials: false,
};

async function open(page: Page, calls: { specs: unknown[]; found: unknown[]; runs: unknown[] }, customServers: unknown[] = []) {
  await page.route('**/api/meta-planner/decompose', (route: Route) => route.fulfill(json(plan)));
  await page.route('**/api/preflight/checklist', (route: Route) =>
    route.fulfill(
      json({
        agents: [{ agent_id: 'main', items: [evernote, github, githubCustom] }],
        registry_notes: [],
        custom_servers: customServers,
      }),
    ),
  );
  await page.route('**/api/preflight/custom-spec', (route: Route) => {
    calls.specs.push(route.request().postDataJSON());
    return route.fulfill(json({ server: 'custom-evernote', host: 'api.evernote.com', spec: SPEC_TEXT }));
  });
  await page.route('**/api/preflight/found-tools', (route: Route) => {
    calls.found.push(route.request().postDataJSON());
    return route.fulfill(json({ status: 'listed', tools: [], tools_truncated: false, reason: null }));
  });
  await page.route('**/api/runs', (route: Route) => {
    calls.runs.push(route.request().postDataJSON());
    return route.fulfill(json({ run_id: 'run-44' }));
  });
  await page.goto('/');
  await page.getByLabel('Describe the task you want to get done').fill(plan.intent);
  await page.getByRole('button', { name: 'Decompose task' }).click();
  await page.getByRole('button', { name: 'Review access', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Review access before this run starts' });
  await expect(dialog).toBeVisible();
  return dialog;
}

test.describe('Pre-Flight: custom servers built with FastMCP', () => {
  test('[P0] a custom server is unticked, labelled, with its tools, its key and its spec', async ({ page }) => {
    const calls = { specs: [] as unknown[], found: [] as unknown[], runs: [] as unknown[] };
    const dialog = await open(page, calls);

    const box = dialog.getByRole('checkbox', { name: /custom-evernote/ });
    await expect(box).not.toBeChecked();
    await expect(box).toBeEnabled();
    await expect(dialog.getByTestId('mcp-source-label').first()).toHaveText(
      'custom: built with FastMCP · calls api.evernote.com',
    );
    const details = dialog.getByTestId('custom-server-details').first();
    await expect(details.getByTestId('custom-server-recommendation')).toHaveText(
      'Evernote has no official MCP server, so this app built a custom one for its API with FastMCP.',
    );
    await expect(details.getByTestId('custom-server-key-note')).toHaveText(
      "⚠ You'll be asked for an Evernote API key when the agent needs it.",
    );
    await expect(details.getByTestId('custom-server-how-to-get')).toHaveText(
      'How to get it: Create a developer token in your account settings.',
    );
    const signup = details.getByTestId('custom-server-signup').getByRole('link', { name: 'https://dev.evernote.com' });
    await expect(signup).toHaveAttribute('target', '_blank');
    await expect(signup).toHaveAttribute('rel', 'noopener noreferrer');

    await log.step('Its tools are listed with "can make changes" flags');
    await details.getByText('2 tools, 1 can make changes').click();
    const tools = details.getByRole('list', { name: 'Tools of custom-evernote' });
    await expect(tools.getByRole('listitem')).toHaveCount(2);
    await expect(tools.getByRole('listitem').nth(1)).toContainText('create_note');
    await expect(tools.getByRole('listitem').nth(1)).toContainText('can make changes');

    await log.step('View spec shows the validated spec, read only');
    const view = details.getByRole('button', { name: 'View spec' });
    await view.click();
    const shown = details.getByTestId('custom-server-spec');
    await expect(shown).toContainText('"base_url": "https://api.evernote.com/v1"');
    await expect(shown).not.toHaveAttribute('contenteditable', /.*/);
    expect(calls.specs).toEqual([{ plan_id: 'plan-44', agent_id: 'main', node_id: 'notes' }]);
    await details.getByRole('button', { name: 'Hide spec' }).click();
    await expect(shown).toHaveCount(0);

    await log.step('Ticking it contacts nothing before the run, and approves it');
    await box.check();
    await dialog.getByRole('button', { name: 'Approve & Run' }).click();
    await expect.poll(() => calls.runs.length).toBe(1);
    expect(calls.found).toEqual([]);
    const decisions = (calls.runs[0] as { decisions: Array<Record<string, unknown>> }).decisions;
    expect(decisions).toEqual([
      { agent_id: 'main', node_id: 'notes', approved: true },
      { agent_id: 'main', node_id: 'ci', approved: true },
      { agent_id: 'main', node_id: 'ci-custom', approved: false },
    ]);
  });

  test('[P0] a server of yours that falls short says why, and both can be ticked', async ({ page }) => {
    const calls = { specs: [] as unknown[], found: [] as unknown[], runs: [] as unknown[] };
    const dialog = await open(page, calls);

    const yours = dialog.getByRole('checkbox', { name: /^github/ });
    const custom = dialog.getByRole('checkbox', { name: /custom-github/ });
    await expect(yours).toBeChecked();
    await expect(custom).not.toBeChecked();
    await expect(dialog.getByTestId('custom-server-falls-short')).toHaveText(
      'Your github server was passed over: it has no list workflow runs',
    );
    await custom.check();
    await expect(yours).toBeChecked();
    await expect(custom).toBeChecked();
  });

  test('[P1] with the setting off, the placeholder says so', async ({ page }) => {
    const calls = { specs: [] as unknown[], found: [] as unknown[], runs: [] as unknown[] };
    const dialog = await open(page, calls, [
      {
        need: 'diagrams',
        service: 'lucid',
        title: 'Lucid',
        named: true,
        label: 'custom: Lucid',
        note: 'Building custom servers is off in Settings',
        reason: 'Lucid has no official MCP server.',
        without_official: [],
        falls_short: null,
      },
    ]);

    const placeholder = dialog.getByTestId('custom-server');
    await expect(placeholder).toContainText('custom: Lucid — Building custom servers is off in Settings');
    await expect(placeholder.getByRole('checkbox')).toHaveCount(0);
  });
});

test.describe('Settings: Build custom servers', () => {
  test('[P0] the switch is on by default and saves with the other setting', async ({ page }) => {
    const saved: unknown[] = [];
    await page.route('**/api/settings/current', (route: Route) => route.fulfill(json({ items: [] })));
    await page.route('**/api/app-settings', (route: Route) => {
      if (route.request().method() === 'PUT') {
        saved.push(route.request().postDataJSON());
        return route.fulfill(json(route.request().postDataJSON()));
      }
      return route.fulfill(json({ registry_search: false, build_custom_servers: true }));
    });

    await page.goto('/');
    await page.getByRole('button', { name: 'Settings' }).click();
    const toggle = page.getByRole('switch', { name: 'Build custom servers' });
    await expect(toggle).toHaveAttribute('aria-checked', 'true');

    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-checked', 'false');
    expect(saved).toEqual([{ registry_search: false, build_custom_servers: false }]);
    await expect(page.getByRole('switch', { name: 'Search the MCP Registry' })).toHaveAttribute('aria-checked', 'false');
  });
});
