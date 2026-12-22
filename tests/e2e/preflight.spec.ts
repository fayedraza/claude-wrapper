import type { Page, Route } from '@playwright/test';
import { test, expect, log } from '../support/merged-fixtures';

// Story 3.1a: Pre-Flight checklist overlay. Decompose, checklist, run start,
// and run status are all intercepted with page.route() -- no real Claude call
// is made and nothing reaches the backend's grant store. Story 3.1b: the
// checklist and run start send only the stored plan's `plan_id`.

function agent(node_id: string, parent_id: string | null, responsibility: string, nodes: unknown[], flight_path: string[], tokens: number) {
  return {
    node_id,
    parent_id,
    responsibility,
    depends_on: [],
    nodes,
    flight_path,
    estimated_tokens: tokens,
    estimated_duration_seconds: tokens / 250,
    estimated_cost_usd: tokens * 2e-6,
  };
}

function node(node_id: string, source: string, source_ref: string | null) {
  return {
    node_id,
    topic: node_id,
    source,
    source_ref,
    neighbors: [],
    required: true,
    status: null,
    telemetry: null,
    live_stream: null,
    checkpoint_ref: null,
  };
}

const blueprint = {
  plan_id: 'plan-1',
  intent: 'add OAuth2 login',
  agents: [
    agent(
      'main-orchestrator',
      null,
      'Coordinate the auth rollout',
      [node('code', 'codebase_file', 'backend/x.py'), node('secrets', 'local_docs', 'config/.env')],
      ['code', 'secrets'],
      1000,
    ),
    agent(
      'auth-worker',
      'main-orchestrator',
      'Scaffold JWT auth',
      [node('gh', 'mcp', 'github_bridge'), node('ctx', 'claude_context', null)],
      ['gh', 'ctx'],
      1000,
    ),
    agent('docs-worker', 'main-orchestrator', 'Write the docs', [node('ctx', 'claude_context', null)], ['ctx'], 500),
  ],
  aggregate_estimated_tokens: 2500,
  aggregate_estimated_duration_seconds: 10,
  aggregate_estimated_cost_usd: 0.005,
};

const checklist = {
  agents: [
    {
      agent_id: 'main-orchestrator',
      items: [
        { agent_id: 'main-orchestrator', node_id: 'code', kind: 'file', target: 'backend/x.py', sensitive: false, outside_project: false, unnamed: false, required: true, saved_grant: true, pre_approved: true },
        { agent_id: 'main-orchestrator', node_id: 'secrets', kind: 'file', target: 'config/.env', sensitive: true, outside_project: false, unnamed: false, required: true, saved_grant: false, pre_approved: false },
      ],
    },
    {
      agent_id: 'auth-worker',
      items: [
        { agent_id: 'auth-worker', node_id: 'gh', kind: 'mcp', target: 'github_bridge', sensitive: false, outside_project: false, unnamed: false, required: false, saved_grant: false, pre_approved: false },
      ],
    },
    { agent_id: 'docs-worker', items: [] },
  ],
};

// The run the mocked backend reports after Approve & Run: already finished,
// so the live updates end straight away (they are covered in run.spec.ts).
const finishedRun = {
  run_id: 'run-1',
  plan_id: 'plan-1',
  intent: 'add OAuth2 login',
  model: 'claude-opus-5-5',
  status: 'completed',
  created_at: '2026-12-15T10:00:00Z',
  finished_at: '2026-12-15T10:00:05Z',
  agents: blueprint.agents.map((a) => ({
    agent_id: a.node_id,
    responsibility: a.responsibility,
    depends_on: [],
    nodes: [],
    status: 'completed',
    result: `${a.node_id} result`,
    error: null,
    input_tokens: 10,
    output_tokens: 5,
    started_at: '2026-12-15T10:00:00Z',
    finished_at: '2026-12-15T10:00:02Z',
  })),
};

// Tests that deliberately return 4xx/5xx opt out of the network-error monitor.
const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };

const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

interface OpenOptions {
  approveBodies?: unknown[];
  plan?: unknown;
  list?: unknown;
  /** Custom run-start handler; defaults to recording the body and returning a run id. */
  onApprove?: (route: Route) => Promise<void>;
  /** Custom checklist handler; defaults to returning `list`. */
  onChecklist?: (route: Route) => Promise<void>;
  expectFooter?: string | null;
}

async function openChecklist(page: Page, approveBodiesOrOptions: unknown[] | OpenOptions = []) {
  const options: OpenOptions = Array.isArray(approveBodiesOrOptions)
    ? { approveBodies: approveBodiesOrOptions }
    : approveBodiesOrOptions;
  const approveBodies = options.approveBodies ?? [];
  const plan = options.plan ?? blueprint;
  const list = options.list ?? checklist;
  await page.route('**/api/meta-planner/decompose', (route: Route) => route.fulfill(json(plan)));
  await page.route('**/api/preflight/checklist', (route: Route) =>
    options.onChecklist ? options.onChecklist(route) : route.fulfill(json(list)),
  );
  await page.route('**/api/runs', (route: Route) => {
    approveBodies.push(route.request().postDataJSON());
    return options.onApprove ? options.onApprove(route) : route.fulfill(json({ run_id: 'run-1' }));
  });
  await page.route('**/api/runs/*/events', (route: Route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      body: `event: run\ndata: ${JSON.stringify(finishedRun)}\n\n`,
    }),
  );

  await page.goto('/');
  await page.getByLabel('Describe the task you want to get done').fill('add OAuth2 login');
  await page.getByRole('button', { name: 'Decompose task' }).click();
  await page.getByRole('button', { name: 'Review access', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Review access before this run starts' });
  await expect(dialog).toBeVisible();
  const footer = options.expectFooter === undefined ? '1 of 3' : options.expectFooter;
  if (footer !== null) await expect(dialog.getByText(footer, { exact: false })).toBeVisible();
  return dialog;
}

// Story 4.3a: a server found in the MCP Registry, as the checklist sends it.
function foundRow() {
  return {
    ...checklist.agents[1].items[0],
    target: 'io.github.ptcg/pokemon-tcg-mcp',
    pre_approved: false,
    found_server: true,
    source_label: 'existing: found online, not installed',
    scope: 'run',
    capability: 'pokemon',
    reason: 'Looks up card prices for the trade screen',
    description: 'Pokémon TCG card prices.',
    publisher: 'ptcg (GitHub)',
    repo_url: 'https://github.com/ptcg/pokemon-tcg-mcp',
    version: '1.2.0',
    runs: 'Runs on your machine (npm)',
    runs_locally: true,
    host: null,
    version_note: 'Pins the package version; its dependencies may change.',
    blocked_by_policy: false,
    // Story 4.3c: the GitHub signals it passed the trust gate with.
    trust_line: '★ 1,234 · updated 3 weeks ago · MIT · github.com/ptcg/pokemon-tcg-mcp',
    trust_repo: 'ptcg/pokemon-tcg-mcp',
    part_of: null,
    setup_needs: [{ name: 'PTCG_API_KEY', description: 'API key from pokemontcg.io', kind: 'env' }],
    uses_credentials: true,
    tools: [],
  };
}

function withFound(item: Record<string, unknown>) {
  return {
    agents: checklist.agents.map((group) => (group.agent_id === 'auth-worker' ? { ...group, items: [item] } : group)),
    registry_notes: [],
  };
}

test.describe('Pre-Flight checklist', () => {
  test('[P0] needed items start checked; sensitive and optional items start unchecked', async ({ page }) => {
    const dialog = await openChecklist(page);

    await expect(dialog.getByRole('checkbox', { name: /backend\/x\.py/ })).toBeChecked();
    await expect(dialog.getByRole('checkbox', { name: /config\/\.env/ })).not.toBeChecked();
    await expect(dialog.getByRole('checkbox', { name: /github_bridge/ })).not.toBeChecked();
    await expect(dialog.getByText('items approved across 3 agents')).toBeVisible();
    await expect(dialog.getByText('No file or MCP access requested')).toBeVisible();
  });

  test('[P0] an optional item is labelled and can be opted into', async ({ page }) => {
    const approveBodies: unknown[] = [];
    const dialog = await openChecklist(page, approveBodies);

    await expect(dialog.locator('label', { hasText: 'github_bridge' }).getByText('optional', { exact: true })).toBeVisible();
    await expect(dialog.locator('label', { hasText: 'backend/x.py' }).getByText('optional', { exact: true })).toHaveCount(0);
    await dialog.getByRole('checkbox', { name: /github_bridge/ }).check();
    await dialog.getByRole('button', { name: 'Approve & Run' }).click();

    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeVisible();
    expect((approveBodies[0] as { decisions: unknown[] }).decisions).toContainEqual({
      agent_id: 'auth-worker',
      node_id: 'gh',
      approved: true,
    });
  });

  test('[P0] a plan with no items says there is nothing to approve and can still run', async ({ page }) => {
    const approveBodies: unknown[] = [];
    const list = { agents: checklist.agents.map((group) => ({ ...group, items: [] })) };
    const dialog = await openChecklist(page, { list, approveBodies, expectFooter: '0 of 0' });

    await expect(dialog.getByText("so there's nothing to approve", { exact: false })).toBeVisible();
    await expect(dialog.getByText('No file or MCP access requested')).toHaveCount(0);
    await dialog.getByRole('button', { name: 'Approve & Run' }).click();

    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeVisible();
    expect((approveBodies[0] as { decisions: unknown[] }).decisions).toEqual([]);
  });

  test('[P0] a sensitive file is flagged with a text note', async ({ page }) => {
    const dialog = await openChecklist(page);

    const sensitiveRow = dialog.locator('label', { hasText: 'config/.env' });
    await expect(sensitiveRow.getByText('Sensitive — this file likely contains secrets', { exact: false })).toBeVisible();
    const plainRow = dialog.locator('label', { hasText: 'backend/x.py' });
    await expect(plainRow.getByText('Sensitive', { exact: false })).toHaveCount(0);
  });

  test('[P0] a configured MCP server shows its source, scope, tools and credentials note', async ({ page }) => {
    // Story 4.1a: the server comes from the developer's own Claude Code
    // configuration; the checklist never carries its configuration.
    const serverItem = {
      ...checklist.agents[1].items[0],
      target: 'github',
      configured_server: true,
      source_label: 'existing: your server',
      scope: 'local',
      status: 'available',
      tools: [
        { name: 'search_issues', description: 'Search the issues.', can_make_changes: false },
        { name: 'create_issue', description: 'Create an issue.', can_make_changes: true },
      ],
      uses_credentials: true,
    };
    const list = {
      agents: checklist.agents.map((group) =>
        group.agent_id === 'auth-worker' ? { ...group, items: [serverItem] } : group,
      ),
    };
    const dialog = await openChecklist(page, { list });

    const row = dialog.locator('label', { hasText: 'github' });
    await expect(row.getByText('existing: your server (local scope)')).toBeVisible();
    await expect(
      row.getByText("This server uses credentials from your configuration; they're never sent to Claude or shown."),
    ).toBeVisible();
    await expect(row.getByText("The agent can call this server's tools while it runs.")).toBeVisible();
    await expect(row.getByText("Agents can't call tools yet.")).toHaveCount(0);

    await log.step('The tool list opens without toggling the checkbox');
    const tools = dialog.getByRole('list', { name: 'Tools of github' });
    await expect(tools).toBeHidden();
    await dialog.getByText('2 tools, 1 can make changes').click();
    await expect(tools).toBeVisible();
    await expect(dialog.getByRole('checkbox', { name: /github/ })).not.toBeChecked();
    const create = tools.getByRole('listitem').filter({ hasText: 'create_issue' });
    await expect(create.getByText('can make changes', { exact: true })).toBeVisible();
    const search = tools.getByRole('listitem').filter({ hasText: 'search_issues' });
    await expect(search.getByText('can make changes', { exact: true })).toHaveCount(0);
  });

  test('[P0] a server found online is unticked, explains why, and warns about its key', async ({ page }) => {
    // Story 4.3a: found in the MCP Registry, never pre-approved.
    const foundItem = foundRow();
    const dialog = await openChecklist(page, { list: withFound(foundItem), expectFooter: null });

    await expect(dialog.getByRole('checkbox', { name: /pokemon-tcg-mcp/ })).not.toBeChecked();
    await expect(dialog.getByText('existing: found online, not installed')).toBeVisible();
    const details = dialog.getByTestId('found-server-details');
    await expect(details).toContainText('Needed for: pokemon — auth-worker: Looks up card prices for the trade screen');
    await expect(details).toContainText('From the MCP Registry: Pokémon TCG card prices.');
    await expect(details).toContainText('Published by ptcg (GitHub) · version 1.2.0 · Runs on your machine (npm)');
    await expect(details.getByTestId('found-server-trust')).toHaveText(
      '★ 1,234 · updated 3 weeks ago · MIT · github.com/ptcg/pokemon-tcg-mcp',
    );
    await expect(details.getByRole('link', { name: 'https://github.com/ptcg/pokemon-tcg-mcp' })).toBeVisible();
    await expect(details).toContainText('Its tools are listed when it starts. Approving lets the agent use any of them.');
    await expect(details).toContainText('Pins the package version; its dependencies may change.');
    await expect(details).toContainText('Runs third-party code on your machine with your permissions.');
    await expect(details).toContainText("⚠ Needs PTCG_API_KEY — API key from pokemontcg.io. You'll be asked for it during the run.");
  });

  test('[P1] a found server in a monorepo says which repository it is part of', async ({ page }) => {
    // Story 4.3c: the repository's own signals apply.
    const monorepo = {
      ...foundRow(),
      trust_line: '★ 71,234 · updated today · MIT · github.com/modelcontextprotocol/servers',
      trust_repo: 'modelcontextprotocol/servers',
      part_of: 'part of modelcontextprotocol/servers',
    };
    const dialog = await openChecklist(page, { list: withFound(monorepo), expectFooter: null });

    await expect(dialog.getByTestId('found-server-trust')).toHaveText(
      '★ 71,234 · updated today · MIT · github.com/modelcontextprotocol/servers · part of modelcontextprotocol/servers',
    );
  });

  test('[P1] Pre-Flight says when found servers were not well-established or could not be checked', async ({ page }) => {
    // Story 4.3c: servers below the bar are never offered.
    const dialog = await openChecklist(page, {
      list: {
        ...checklist,
        registry_notes: [
          'Found 3 servers for pokemon, none well-established enough',
          "Couldn't check 2 servers for geolocation (GitHub didn't answer)",
        ],
      },
    });

    const notes = dialog.getByRole('list', { name: 'MCP Registry search' });
    await expect(notes).toContainText('Found 3 servers for pokemon, none well-established enough.');
    await expect(notes).toContainText("Couldn't check 2 servers for geolocation (GitHub didn't answer).");
  });

  test('[P1] Pre-Flight says what the MCP Registry search came to', async ({ page }) => {
    const dialog = await openChecklist(page, {
      list: { ...checklist, registry_notes: ['The MCP Registry search was partial', "Servers were found online, but the plan doesn't use them"] },
    });

    const notes = dialog.getByRole('list', { name: 'MCP Registry search' });
    await expect(notes).toContainText('The MCP Registry search was partial.');
    await expect(notes).toContainText("Servers were found online, but the plan doesn't use them.");
  });

  test('[P0] ticking a keyless found server lists its tools; an unticked tool is left out of the decision', async ({ page }) => {
    const keyless = {
      ...foundRow(),
      setup_needs: [],
      uses_credentials: false,
    };
    const listed: unknown[] = [];
    await page.route('**/api/preflight/found-tools', (route: Route) => {
      listed.push(route.request().postDataJSON());
      return route.fulfill(
        json({
          status: 'listed',
          tools_truncated: false,
          reason: null,
          tools: [
            { name: 'card_price', description: 'Look up a price.', can_make_changes: false },
            { name: 'buy_card', description: 'Buy a card.', can_make_changes: true },
          ],
        }),
      );
    });
    const approveBodies: unknown[] = [];
    const dialog = await openChecklist(page, { list: withFound(keyless), approveBodies, expectFooter: null });

    await dialog.getByRole('checkbox', { name: /pokemon-tcg-mcp/ }).check();
    const tools = dialog.getByRole('list', { name: `Tools of ${keyless.target}` });
    await expect(tools).toBeVisible();
    expect(listed).toEqual([{ plan_id: blueprint.plan_id, agent_id: 'auth-worker', node_id: keyless.node_id }]);
    await expect(tools.getByRole('listitem').filter({ hasText: 'buy_card' }).getByText('can make changes')).toBeVisible();
    await tools.getByRole('checkbox', { name: 'buy_card' }).uncheck();

    await dialog.getByRole('button', { name: 'Approve & Run' }).click();
    await expect.poll(() => approveBodies.length).toBe(1);
    const decisions = (approveBodies[0] as { decisions: Array<Record<string, unknown>> }).decisions;
    const decision = decisions.find((d) => d.node_id === keyless.node_id);
    expect(decision).toEqual({ agent_id: 'auth-worker', node_id: keyless.node_id, approved: true, tools: ['card_price'] });
  });

  test('[P1] a found server that fails to list says why on its row', async ({ page }) => {
    await page.route('**/api/preflight/found-tools', (route: Route) =>
      route.fulfill(json({ status: 'failed', tools: [], tools_truncated: false, reason: "its command wasn't found" })),
    );
    const dialog = await openChecklist(page, { list: withFound({ ...foundRow(), setup_needs: [] }), expectFooter: null });

    await dialog.getByRole('checkbox', { name: /pokemon-tcg-mcp/ }).check();
    await expect(dialog.getByTestId('found-server-details').getByRole('alert')).toHaveText(
      "Couldn't start it: its command wasn't found",
    );
  });

  test('[P0] a found server that needs a key can be ticked and approved without being started', async ({ page }) => {
    let listed = 0;
    await page.route('**/api/preflight/found-tools', (route: Route) => {
      listed += 1;
      return route.fulfill(json({ status: 'needs_setup', tools: [], tools_truncated: false, reason: null }));
    });
    const approveBodies: unknown[] = [];
    const dialog = await openChecklist(page, { list: withFound(foundRow()), approveBodies, expectFooter: null });

    await dialog.getByRole('checkbox', { name: /pokemon-tcg-mcp/ }).check();
    await expect(dialog.getByText('Its tools are listed when it starts. Approving lets the agent use any of them.')).toBeVisible();
    await dialog.getByRole('button', { name: 'Approve & Run' }).click();

    await expect.poll(() => approveBodies.length).toBe(1);
    const decisions = (approveBodies[0] as { decisions: Array<Record<string, unknown>> }).decisions;
    expect(decisions.find((d) => d.node_id === foundRow().node_id)).toEqual({
      agent_id: 'auth-worker',
      node_id: foundRow().node_id,
      approved: true,
    });
    expect(listed).toBe(0);
  });

  test('[P1] a found server the policy denies is marked and cannot be ticked', async ({ page }) => {
    const dialog = await openChecklist(page, {
      list: withFound({ ...foundRow(), blocked_by_policy: true }),
      expectFooter: null,
    });

    await expect(dialog.getByRole('checkbox', { name: /pokemon-tcg-mcp/ })).toBeDisabled();
    await expect(dialog.getByTestId('found-server-details')).toContainText("Blocked by your organisation's policy");
  });

  test('[P1] a hosted found server says where tool requests go', async ({ page }) => {
    const hosted = {
      ...foundRow(),
      target: 'com.example/cards',
      runs: 'Hosted at mcp.example.com',
      runs_locally: false,
      host: 'mcp.example.com',
      version_note: null,
    };
    const dialog = await openChecklist(page, { list: withFound(hosted), expectFooter: null });

    const details = dialog.getByTestId('found-server-details');
    await expect(details).toContainText("Sends the agent's tool requests, which may include project details, to mcp.example.com.");
    await expect(details).not.toContainText('Runs third-party code on your machine');
  });

  test('[P1] a configured server with no tools or only read-only tools, no credentials, and other servers', async ({ page }) => {
    const base = {
      ...checklist.agents[1].items[0],
      configured_server: true,
      source_label: 'existing: your server',
      scope: 'user',
      status: 'available',
      uses_credentials: false,
    };
    const empty = { ...base, node_id: 'gh', target: 'empty_server', tools: [] };
    const readOnly = {
      ...base,
      node_id: 'ro',
      target: 'docs_server',
      tools: [{ name: 'read_doc', description: 'Read a doc.', can_make_changes: false }],
    };
    const list = {
      agents: checklist.agents.map((group) =>
        group.agent_id === 'auth-worker' ? { ...group, items: [empty, readOnly] } : group,
      ),
      other_servers: [
        { name: 'db', scope: 'project', status: 'not_approved', reason: 'Not approved in Claude Code yet' },
        { name: 'corp', scope: 'user', status: 'blocked', reason: "Blocked by your organisation's policy" },
        { name: 'broken', scope: 'local', status: 'failed', reason: "Couldn't start: its command wasn't found" },
      ],
    };
    const dialog = await openChecklist(page, { list, expectFooter: '1 of 4' });

    await expect(dialog.getByText('This server lists no tools.')).toBeVisible();
    await expect(dialog.getByText('1 tool, all read-only')).toBeVisible();
    await expect(dialog.getByText('credentials from your configuration', { exact: false })).toHaveCount(0);

    await log.step('Servers the plan does not use are listed with their status');
    const others = dialog.getByRole('region', { name: 'Your other MCP servers' });
    await expect(others).toBeVisible();
    await expect(others.getByRole('listitem').filter({ hasText: 'db' })).toContainText('Not approved in Claude Code yet');
    await expect(others.getByRole('listitem').filter({ hasText: 'corp' })).toContainText("Blocked by your organisation's policy");
    await expect(others.getByRole('listitem').filter({ hasText: 'broken' })).toContainText(
      "Couldn't start: its command wasn't found",
    );
    await expect(others.getByRole('checkbox')).toHaveCount(0);
  });

  test('[P1] a project server named like a saved permission starts unchecked with a note', async ({ page }) => {
    const item = {
      ...checklist.agents[1].items[0],
      target: 'github',
      required: true,
      configured_server: true,
      source_label: 'existing: your server',
      scope: 'project',
      status: 'available',
      tools: [],
      uses_credentials: false,
      grant_name_only: true,
      pre_approved: false,
    };
    const list = {
      agents: checklist.agents.map((group) => (group.agent_id === 'auth-worker' ? { ...group, items: [item] } : group)),
    };
    const dialog = await openChecklist(page, { list });

    await expect(dialog.getByRole('checkbox', { name: /github/ })).not.toBeChecked();
    await expect(
      dialog.getByText("Matches a saved permission's name, but it comes from this project's .mcp.json."),
    ).toBeVisible();
  });

  test('[P0] unchecking an item then Approve & Run sends every decision and starts the run', async ({ page }) => {
    const approveBodies: unknown[] = [];
    const dialog = await openChecklist(page, approveBodies);

    await log.step('Reject the pre-checked file, approve the MCP server');
    await dialog.getByRole('checkbox', { name: /backend\/x\.py/ }).uncheck();
    await dialog.getByRole('checkbox', { name: /github_bridge/ }).check();
    await expect(dialog.getByText('1 of 3', { exact: false })).toBeVisible();
    await dialog.getByRole('button', { name: 'Approve & Run' }).click();

    await expect(page.getByRole('dialog')).toHaveCount(0);
    expect(approveBodies).toHaveLength(1);
    const body = approveBodies[0] as { plan_id: string; blueprint?: unknown; decisions: unknown[] };
    expect(body.plan_id).toBe('plan-1');
    expect(body.blueprint).toBeUndefined();
    expect(body.decisions).toEqual([
      { agent_id: 'main-orchestrator', node_id: 'code', approved: false },
      { agent_id: 'main-orchestrator', node_id: 'secrets', approved: false },
      { agent_id: 'auth-worker', node_id: 'gh', approved: true },
    ]);

    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeFocused();
    await expect(page.getByText('claude-opus-5-5')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Review access', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Review access again' })).toHaveCount(0);

    await log.step('Resubmitting an intent clears the run view');
    await page.getByRole('button', { name: 'Decompose task' }).click();
    await expect(page.getByRole('button', { name: 'Review access', exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toHaveCount(0);
  });

  test('[P1] Reject all unchecks every box and still allows Approve & Run', async ({ page }) => {
    const approveBodies: unknown[] = [];
    const dialog = await openChecklist(page, approveBodies);

    await dialog.getByRole('button', { name: 'Reject all' }).click();

    for (const box of await dialog.getByRole('checkbox').all()) {
      await expect(box).not.toBeChecked();
    }
    await expect(dialog.getByText('0 of 3', { exact: false })).toBeVisible();
    const approve = dialog.getByRole('button', { name: 'Approve & Run' });
    await expect(approve).toBeEnabled();
    await approve.click();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeVisible();
    const body = approveBodies[0] as { decisions: { approved: boolean }[] };
    expect(body.decisions.every((d) => !d.approved)).toBe(true);
  });

  test('[P0] focus stays inside the overlay and Escape returns focus to Review access', async ({ page }) => {
    const dialog = await openChecklist(page);

    await log.step('Tab past the last control wraps inside the dialog');
    await expect(dialog.getByRole('button', { name: 'Close access review' })).toBeFocused();
    for (let i = 0; i < 8; i++) {
      await page.keyboard.press('Tab');
      expect(await dialog.evaluate((el) => el.contains(document.activeElement))).toBe(true);
    }
    await page.keyboard.press('Shift+Tab');
    expect(await dialog.evaluate((el) => el.contains(document.activeElement))).toBe(true);

    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Review access', exact: true })).toBeFocused();
  });

  test('[P1] clicking the backdrop closes the overlay', async ({ page }) => {
    await openChecklist(page);

    await page.mouse.click(5, 5);

    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Review access', exact: true })).toBeFocused();
  });
  test('[P0] focus trap wraps last to first on Tab and first to last on Shift+Tab', async ({ page }) => {
    const dialog = await openChecklist(page);
    const close = dialog.getByRole('button', { name: 'Close access review' });
    const approve = dialog.getByRole('button', { name: 'Approve & Run' });

    await expect(close).toBeFocused();
    await page.keyboard.press('Shift+Tab');
    await expect(approve).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(close).toBeFocused();
  });

  test('[P0] a 400 from run start shows the backend message and keeps the dialog open', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const dialog = await openChecklist(page, {
      onApprove: (route) =>
        route.fulfill({
          status: 400,
          contentType: 'application/json',
          body: JSON.stringify({
            error_code: 'preflight.invalid_decision',
            message: "Unknown agent 'ghost'",
            node_id: null,
          }),
        }),
    });

    await dialog.getByRole('button', { name: 'Approve & Run' }).click();

    await expect(dialog.getByRole('alert')).toHaveText("Unknown agent 'ghost'");
    await expect(dialog).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toHaveCount(0);
    await expect(dialog.getByRole('button', { name: 'Approve & Run' })).toBeEnabled();
  });

  test('[P1] a failed checklist load offers Try again, which refetches', SKIP_NETWORK_MONITORING, async ({ page }) => {
    // Fails until "Try again" is clicked. A flag rather than a call count:
    // React dev mode mounts effects twice, so the first open can fetch twice.
    let failing = true;
    let callsAfterRetry = 0;
    const dialog = await openChecklist(page, {
      expectFooter: null,
      onChecklist: (route) => {
        if (!failing) callsAfterRetry += 1;
        if (failing) {
          return route.fulfill({
            status: 500,
            contentType: 'application/json',
            body: JSON.stringify({ error_code: 'settings.io_error', message: 'Checklist exploded', node_id: null }),
          });
        }
        return route.fulfill(json(checklist));
      },
    });

    await expect(dialog.getByRole('alert')).toHaveText('Checklist exploded');
    failing = false;
    await dialog.getByRole('button', { name: 'Try again' }).click();

    await expect(dialog.getByRole('checkbox', { name: /backend\/x\.py/ })).toBeChecked();
    await expect(dialog.getByText('1 of 3', { exact: false })).toBeVisible();
    expect(callsAfterRetry).toBeGreaterThanOrEqual(1);
  });

  test('[P0] the same item node id on two agents is decided independently', async ({ page }) => {
    const sharedNode = node('code', 'codebase_file', 'shared.py');
    const plan = {
      ...blueprint,
      agents: [
        agent('main-orchestrator', null, 'Coordinate', [sharedNode], ['code'], 500),
        agent('auth-worker', 'main-orchestrator', 'Scaffold', [sharedNode], ['code'], 500),
      ],
    };
    const item = (agent_id: string) => ({
      agent_id,
      node_id: 'code',
      kind: 'file',
      target: 'shared.py',
      sensitive: false,
      outside_project: false,
      unnamed: false,
      required: true,
      saved_grant: false,
      pre_approved: true,
    });
    const list = {
      agents: [
        { agent_id: 'main-orchestrator', items: [item('main-orchestrator')] },
        { agent_id: 'auth-worker', items: [item('auth-worker')] },
      ],
    };
    const approveBodies: unknown[] = [];
    const dialog = await openChecklist(page, { plan, list, approveBodies, expectFooter: '2 of 2' });

    const mainBox = dialog.getByRole('region', { name: 'Access for main-orchestrator' }).getByRole('checkbox');
    const workerBox = dialog.getByRole('region', { name: 'Access for auth-worker' }).getByRole('checkbox');
    await mainBox.uncheck();

    await expect(mainBox).not.toBeChecked();
    await expect(workerBox).toBeChecked();
    await dialog.getByRole('button', { name: 'Approve & Run' }).click();
    await expect(page.getByRole('heading', { name: 'Run', exact: true })).toBeVisible();
    expect((approveBodies[0] as { decisions: unknown[] }).decisions).toEqual([
      { agent_id: 'main-orchestrator', node_id: 'code', approved: false },
      { agent_id: 'auth-worker', node_id: 'code', approved: true },
    ]);
  });

  test('[P1] the checklist is requested by plan_id only', async ({ page }) => {
    const checklistBodies: unknown[] = [];
    await openChecklist(page, {
      onChecklist: (route) => {
        checklistBodies.push(route.request().postDataJSON());
        return route.fulfill(json(checklist));
      },
    });

    expect(checklistBodies.length).toBeGreaterThanOrEqual(1);
    for (const body of checklistBodies) expect(body).toEqual({ plan_id: 'plan-1' });
  });

  test('[P0] an expired plan shows the backend message', SKIP_NETWORK_MONITORING, async ({ page }) => {
    const dialog = await openChecklist(page, {
      onApprove: (route) =>
        route.fulfill({
          status: 404,
          contentType: 'application/json',
          body: JSON.stringify({
            error_code: 'preflight.plan_not_found',
            message: "Plan 'plan-1' was not found or has expired. Plan the task again.",
            node_id: null,
          }),
        }),
    });

    await dialog.getByRole('button', { name: 'Approve & Run' }).click();

    await expect(dialog.getByRole('alert')).toHaveText("Plan 'plan-1' was not found or has expired. Plan the task again.");
  });
});
