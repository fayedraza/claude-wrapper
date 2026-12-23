import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';

// Story 4.3e: planning with official servers first. A service you named
// uses its own server (from the app's built-in list), with a reason, what
// it needs from you and where to sign up; Story 4.3f: one that signs you in
// is ticked, with a warning of what you'll be asked for during the run, and
// is never contacted before the run. With no service named, the service with an
// official server is chosen and the others show as "no official server". A
// capability with no official server is a "custom" placeholder row. Every
// backend call is mocked with page.route(): no real Claude call, registry
// or MCP server.

const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

function mcpNode(node_id: string, source_ref: string) {
  return {
    node_id,
    topic: 'messages',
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
  plan_id: 'plan-1',
  intent: 'post the summary to Slack and save my notes somewhere',
  agents: [
    {
      node_id: 'main',
      parent_id: null,
      responsibility: 'Post and save',
      depends_on: [],
      nodes: [mcpNode('post', 'com.slack/mcp'), mcpNode('notes', 'com.notion/mcp')],
      flight_path: ['post', 'notes'],
      estimated_tokens: 1000,
      estimated_duration_seconds: 4,
      estimated_cost_usd: 0.002,
    },
  ],
  aggregate_estimated_tokens: 1000,
  aggregate_estimated_duration_seconds: 4,
  aggregate_estimated_cost_usd: 0.002,
};

function listedRow(node_id: string, target: string, title: string, domain: string, more: Record<string, unknown>) {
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
    pre_approved: true,
    found_server: true,
    source_label: 'existing: found online, not installed',
    scope: 'run',
    reason: 'Does the step',
    description: `${title}'s own hosted MCP server.`,
    publisher: domain,
    version: null,
    runs: `Hosted at mcp.${domain}`,
    runs_locally: false,
    host: `mcp.${domain}`,
    blocked_by_policy: false,
    setup_needs: [],
    uses_credentials: false,
    tools: [],
    official: domain,
    official_line: `official · ${title}'s server at mcp.${domain}`,
    recommended: true,
    alternative_of: null,
    needs_sign_in: true,
    signup_url: `https://${domain}`,
    without_official: [],
    ...more,
  };
}

const slackRow = listedRow('post', 'com.slack/mcp', 'Slack', 'slack.com', {
  capability: 'messaging',
  recommendation: "You asked for Slack; this is Slack's own MCP server.",
  access_need: "Needs a Slack app's client ID",
  sign_in_note: null,
  sign_in_warning: "You'll be asked for a Slack app's client ID and to sign in when the agent needs it.",
});

const notionRow = listedRow('notes', 'com.notion/mcp', 'Notion', 'notion.com', {
  capability: 'notes',
  recommendation: 'Notion fits notes best and has an official MCP server: Pages and databases',
  access_need: 'Needs a Notion sign-in',
  sign_in_note: null,
  sign_in_warning: "You'll be asked to sign in to Notion when the agent needs it.",
  without_official: [
    { title: 'Evernote', checked: true },
    { title: 'Googledocs', checked: false },
  ],
});

const customServer = {
  need: 'diagrams',
  service: 'lucid',
  title: 'lucid',
  named: false,
  label: 'custom: lucid',
  note: 'no official MCP server; a custom FastMCP server will be built for its API (coming in Story 4.4)',
  reason: 'lucid has no official MCP server, so a custom one will be built for its API.',
  without_official: [{ title: 'Drawio', checked: true }],
};

async function open(page: Page, foundToolsCalls: unknown[], approveBodies: unknown[]) {
  await page.route('**/api/meta-planner/decompose', (route: Route) => route.fulfill(json(plan)));
  await page.route('**/api/preflight/checklist', (route: Route) =>
    route.fulfill(
      json({
        agents: [{ agent_id: 'main', items: [slackRow, notionRow] }],
        registry_notes: [],
        custom_servers: [customServer],
      }),
    ),
  );
  await page.route('**/api/preflight/found-tools', (route: Route) => {
    foundToolsCalls.push(route.request().postDataJSON());
    return route.fulfill(json({ status: 'needs_sign_in', tools: [], tools_truncated: false, reason: null }));
  });
  await page.route('**/api/runs', (route: Route) => {
    approveBodies.push(route.request().postDataJSON());
    return route.fulfill(json({ run_id: 'run-1' }));
  });
  await page.goto('/');
  await page.getByLabel('Describe the task you want to get done').fill(plan.intent);
  await page.getByRole('button', { name: 'Decompose task' }).click();
  await page.getByRole('button', { name: 'Review access', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Review access before this run starts' });
  await expect(dialog).toBeVisible();
  return dialog;
}

test.describe('Pre-Flight: official servers first', () => {
  test('[P0] a named service shows its own server, why, what it needs and where to sign up', async ({ page }) => {
    const calls: unknown[] = [];
    const approveBodies: unknown[] = [];
    const dialog = await open(page, calls, approveBodies);

    const slack = dialog.getByRole('checkbox', { name: /com\.slack\/mcp/ });
    await expect(slack).toBeChecked();
    await expect(slack).toBeEnabled();
    const details = dialog.getByTestId('found-server-details').first();
    await expect(details.getByTestId('found-server-official')).toHaveText("official · Slack's server at mcp.slack.com");
    await expect(details.getByTestId('found-server-recommendation')).toHaveText(
      "Recommended: You asked for Slack; this is Slack's own MCP server.",
    );
    await expect(details.getByTestId('found-server-access-need')).toHaveText("Needs a Slack app's client ID");
    await expect(details.getByTestId('found-server-sign-in')).toHaveText(
      "⚠ You'll be asked for a Slack app's client ID and to sign in when the agent needs it.",
    );
    await expect(details.getByTestId('found-server-sign-in-note')).toHaveCount(0);
    await expect(details).not.toContainText('version');

    await log.step('The sign-up link opens a new tab, without the opener');
    const signup = details.getByTestId('found-server-signup').getByRole('link', { name: 'https://slack.com' });
    await expect(details.getByTestId('found-server-signup')).toContainText('No account? Sign up at https://slack.com');
    await expect(signup).toHaveAttribute('href', 'https://slack.com');
    await expect(signup).toHaveAttribute('target', '_blank');
    await expect(signup).toHaveAttribute('rel', 'noopener noreferrer');

    await log.step('Unticking and ticking it again contacts nothing before the run');
    await slack.uncheck();
    await slack.check();
    await expect(slack).toBeChecked();
    expect(calls).toEqual([]);

    await log.step('Both rows are approved');
    await dialog.getByRole('button', { name: 'Approve & Run' }).click();
    await expect.poll(() => approveBodies.length).toBe(1);
    const decisions = (approveBodies[0] as { decisions: Array<Record<string, unknown>> }).decisions;
    expect(decisions).toEqual([
      { agent_id: 'main', node_id: 'post', approved: true },
      { agent_id: 'main', node_id: 'notes', approved: true },
    ]);
    expect(calls).toEqual([]);
  });

  test('[P0] an unnamed need shows the chosen service and the others as "no official server"', async ({ page }) => {
    const dialog = await open(page, [], []);

    const notion = dialog.getByTestId('found-server-details').nth(1);
    await expect(notion.getByTestId('found-server-recommendation')).toHaveText(
      'Recommended: Notion fits notes best and has an official MCP server: Pages and databases',
    );
    const others = dialog.getByTestId('found-server-alternatives');
    await expect(others.locator('summary')).toHaveText('2 other services do this');
    await expect(others.getByTestId('no-official-server').first()).toBeHidden();
    await others.locator('summary').click();
    await expect(others.getByTestId('no-official-server')).toHaveText([
      'Evernote — no official server',
      'Googledocs — not checked',
    ]);
  });

  test('[P0] a capability with no official server is a custom placeholder that cannot be ticked', async ({ page }) => {
    const dialog = await open(page, [], []);

    const custom = dialog.getByTestId('custom-server');
    await expect(custom).toContainText(
      'custom: lucid — no official MCP server; a custom FastMCP server will be built for its API (coming in Story 4.4)',
    );
    await expect(custom).toContainText(
      'Needed for: diagrams — lucid has no official MCP server, so a custom one will be built for its API.',
    );
    await expect(custom.getByRole('checkbox')).toHaveCount(0);
    await custom.getByText('1 other service does this').click();
    await expect(custom.getByTestId('no-official-server')).toHaveText('Drawio — no official server');
    await expect(dialog.getByText('2 of 2 selected')).toBeVisible();
  });

  test('[P1] a community server from an older plan is shown but cannot be ticked', async ({ page }) => {
    const old = {
      ...listedRow('notes', 'io.github.ann/notes', 'Notes', 'example.com', {}),
      official: null,
      official_line: null,
      pre_approved: false,
      needs_sign_in: false,
      sign_in_note: null,
      sign_in_warning: null,
      signup_url: null,
      not_offered: true,
      not_offered_note: "No longer offered: not the service's own server",
    };
    await page.route('**/api/meta-planner/decompose', (route: Route) => route.fulfill(json(plan)));
    await page.route('**/api/preflight/checklist', (route: Route) =>
      route.fulfill(json({ agents: [{ agent_id: 'main', items: [old] }], registry_notes: [], custom_servers: [] })),
    );
    await page.goto('/');
    await page.getByLabel('Describe the task you want to get done').fill(plan.intent);
    await page.getByRole('button', { name: 'Decompose task' }).click();
    await page.getByRole('button', { name: 'Review access', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Review access before this run starts' });

    await expect(dialog.getByTestId('found-server-not-offered')).toHaveText("No longer offered: not the service's own server");
    await expect(dialog.getByRole('checkbox', { name: /io\.github\.ann\/notes/ })).toBeDisabled();
  });
});
