import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';

// Story 4.3d: an official server (its registry namespace is the domain it is
// hosted on) is recommended and ticked in Pre-Flight, labelled
// "official · hosted by <domain>", with the other servers for the same
// capability collapsed under it; one that asks for a sign-in can't be
// ticked. Example domains only. Every backend call is mocked with
// page.route(): no real Claude call, registry or MCP server.

const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

function mcpNode(node_id: string, source_ref: string, required: boolean) {
  return {
    node_id,
    topic: 'notes',
    source: 'mcp',
    source_ref,
    neighbors: [],
    required,
    status: null,
    telemetry: null,
    live_stream: null,
    checkpoint_ref: null,
  };
}

const plan = {
  plan_id: 'plan-1',
  intent: 'keep my notes organised',
  agents: [
    {
      node_id: 'main',
      parent_id: null,
      responsibility: 'Organise the notes',
      depends_on: [],
      nodes: [
        mcpNode('notes', 'com.example/mcp', true),
        mcpNode('notes_alt_2', 'io.github.ann/notes', false),
        mcpNode('notes_alt_3', 'io.github.bob/notes', false),
      ],
      flight_path: ['notes'],
      estimated_tokens: 1000,
      estimated_duration_seconds: 4,
      estimated_cost_usd: 0.002,
    },
  ],
  aggregate_estimated_tokens: 1000,
  aggregate_estimated_duration_seconds: 4,
  aggregate_estimated_cost_usd: 0.002,
};

function found(node_id: string, target: string, more: Record<string, unknown>) {
  return {
    agent_id: 'main',
    node_id,
    kind: 'mcp',
    target,
    sensitive: false,
    outside_project: false,
    unnamed: false,
    required: node_id === 'notes',
    saved_grant: false,
    pre_approved: false,
    found_server: true,
    source_label: 'existing: found online, not installed',
    scope: 'run',
    capability: 'notes',
    reason: 'Saves the formatted notes',
    description: 'Notes server.',
    version: '1.0.0',
    runs_locally: false,
    blocked_by_policy: false,
    setup_needs: [],
    uses_credentials: false,
    tools: [],
    recommended: false,
    recommendation: null,
    alternative_of: null,
    needs_sign_in: false,
    sign_in_note: null,
    ...more,
  };
}

const officialRow = found('notes', 'com.example/mcp', {
  pre_approved: true,
  publisher: 'example.com',
  runs: 'Hosted at mcp.example.com',
  host: 'mcp.example.com',
  official: 'example.com',
  official_line: 'official · hosted by example.com',
  trust_line: null,
  recommended: true,
  recommendation: "It is example.com's own server and has the note tools the step needs.",
});

const communityRow = (node_id: string, owner: string) =>
  found(node_id, `io.github.${owner}/notes`, {
    publisher: `${owner} (GitHub)`,
    runs: 'Runs on your machine (npm)',
    runs_locally: true,
    trust_line: `★ 900 · updated 3 weeks ago · MIT · github.com/${owner}/notes`,
    trust_repo: `${owner}/notes`,
    alternative_of: 'notes',
  });

const checklist = (items: unknown[]) => ({ agents: [{ agent_id: 'main', items }], registry_notes: [] });

const listedTools = {
  status: 'listed',
  tools_truncated: false,
  reason: null,
  tools: [{ name: 'add_note', description: 'Add a note.', can_make_changes: true }],
};

async function open(page: Page, items: unknown[], foundTools: (route: Route) => Promise<void>, approveBodies: unknown[] = []) {
  await page.route('**/api/meta-planner/decompose', (route: Route) => route.fulfill(json(plan)));
  await page.route('**/api/preflight/checklist', (route: Route) => route.fulfill(json(checklist(items))));
  await page.route('**/api/preflight/found-tools', foundTools);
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

test.describe('Pre-Flight: official servers and recommendations', () => {
  test('[P0] the official server is recommended, ticked, labelled and lists its tools; alternatives expand', async ({ page }) => {
    const listed: unknown[] = [];
    const approveBodies: unknown[] = [];
    const dialog = await open(
      page,
      [officialRow, communityRow('notes_alt_2', 'ann'), communityRow('notes_alt_3', 'bob')],
      (route) => {
        listed.push(route.request().postDataJSON());
        return route.fulfill(json(listedTools));
      },
      approveBodies,
    );

    const official = dialog.getByRole('checkbox', { name: /com\.example\/mcp/ });
    await expect(official).toBeChecked();
    await expect(dialog.getByTestId('found-server-recommended')).toHaveText('Recommended');
    const details = dialog.getByTestId('found-server-details').first();
    await expect(details.getByTestId('found-server-official')).toHaveText('official · hosted by example.com');
    await expect(details.getByTestId('found-server-trust')).toHaveCount(0);
    await expect(details.getByTestId('found-server-recommendation')).toHaveText(
      "Recommended: It is example.com's own server and has the note tools the step needs.",
    );

    await log.step('Ticked from the start, so its tools are listed straight away');
    await expect(dialog.getByRole('list', { name: 'Tools of com.example/mcp' })).toBeVisible();
    expect(listed).toEqual([{ plan_id: 'plan-1', agent_id: 'main', node_id: 'notes' }]);

    await log.step('The alternatives are collapsed, unticked, and can be ticked too');
    const alternatives = dialog.getByTestId('found-server-alternatives');
    const ann = dialog.getByRole('checkbox', { name: /io\.github\.ann\/notes/ });
    await expect(ann).toBeHidden();
    await alternatives.getByText('2 other servers do this').click();
    await expect(ann).toBeVisible();
    await expect(ann).not.toBeChecked();
    await expect(dialog.getByRole('checkbox', { name: /io\.github\.bob\/notes/ })).not.toBeChecked();
    await expect(alternatives.getByTestId('found-server-trust').first()).toHaveText(
      '★ 900 · updated 3 weeks ago · MIT · github.com/ann/notes',
    );
    await ann.check();
    await expect(official).toBeChecked();

    await dialog.getByRole('button', { name: 'Approve & Run' }).click();
    await expect.poll(() => approveBodies.length).toBe(1);
    const decisions = (approveBodies[0] as { decisions: Array<Record<string, unknown>> }).decisions;
    expect(decisions).toContainEqual({ agent_id: 'main', node_id: 'notes', approved: true, tools: ['add_note'] });
    expect(decisions).toContainEqual({ agent_id: 'main', node_id: 'notes_alt_2', approved: true, tools: ['add_note'] });
    expect(decisions).toContainEqual({ agent_id: 'main', node_id: 'notes_alt_3', approved: false });
  });

  test('[P0] an official server that asks for a sign-in is unticked and cannot be ticked', async ({ page }) => {
    const dialog = await open(page, [officialRow], (route) =>
      route.fulfill(
        json({
          status: 'needs_sign_in',
          tools: [],
          tools_truncated: false,
          reason: "Needs an example.com sign-in, which this app can't do yet",
        }),
      ),
    );

    const official = dialog.getByRole('checkbox', { name: /com\.example\/mcp/ });
    await expect(dialog.getByTestId('found-server-sign-in')).toHaveText(
      "Needs an example.com sign-in, which this app can't do yet",
    );
    await expect(official).not.toBeChecked();
    await expect(official).toBeDisabled();
  });

  test('[P1] one alternative reads "1 other server does this"', async ({ page }) => {
    const dialog = await open(page, [officialRow, communityRow('notes_alt_2', 'ann')], (route) =>
      route.fulfill(json(listedTools)),
    );

    await expect(dialog.getByTestId('found-server-alternatives').locator('summary')).toHaveText('1 other server does this');
  });

  test('[P0] when the recommended server needs a sign-in, its alternatives open but none is ticked', async ({ page }) => {
    const dialog = await open(page, [officialRow, communityRow('notes_alt_2', 'ann')], (route) => {
      const body = route.request().postDataJSON() as { node_id: string };
      return route.fulfill(
        json(
          body.node_id === 'notes'
            ? { status: 'needs_sign_in', tools: [], tools_truncated: false, reason: "Needs an example.com sign-in, which this app can't do yet" }
            : listedTools,
        ),
      );
    });

    const alternatives = dialog.getByTestId('found-server-alternatives');
    await expect(alternatives.locator('summary')).toHaveText("Can't use the recommended server — 1 other server does this");
    const ann = dialog.getByRole('checkbox', { name: /io\.github\.ann\/notes/ });
    await expect(ann).toBeVisible();
    await expect(ann).not.toBeChecked();
    await expect(dialog.getByRole('checkbox', { name: /com\.example\/mcp/ })).toBeDisabled();
  });

  test('[P1] a row already known to need a sign-in is disabled and never listed', async ({ page }) => {
    let listed = 0;
    const dialog = await open(
      page,
      [
        {
          ...officialRow,
          pre_approved: false,
          needs_sign_in: true,
          sign_in_note: "Needs an example.com sign-in, which this app can't do yet",
        },
      ],
      (route) => {
        listed += 1;
        return route.fulfill(json(listedTools));
      },
    );

    await expect(dialog.getByRole('checkbox', { name: /com\.example\/mcp/ })).toBeDisabled();
    await expect(dialog.getByTestId('found-server-sign-in')).toBeVisible();
    expect(listed).toBe(0);
  });

  test('[P1] a third-party recommendation has the badge and reason but starts unticked', async ({ page }) => {
    const recommended = {
      ...communityRow('notes', 'ann'),
      alternative_of: null,
      recommended: true,
      recommendation: 'Ranked first: most stars',
    };
    const dialog = await open(page, [recommended], (route) => route.fulfill(json(listedTools)));

    await expect(dialog.getByTestId('found-server-recommended')).toHaveText('Recommended');
    await expect(dialog.getByTestId('found-server-recommendation')).toHaveText('Recommended: Ranked first: most stars');
    await expect(dialog.getByRole('checkbox', { name: /io\.github\.ann\/notes/ })).not.toBeChecked();
    await expect(dialog.getByTestId('found-server-alternatives')).toHaveCount(0);
  });
});
