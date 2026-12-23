import type { Page, Route } from '@playwright/test';
import { test, expect } from '../support/merged-fixtures';
import { json, startRun, view } from '../support/live-run';

// Story 4.3b: after a run that used a server found online, offer to keep it
// in the developer's Claude Code config: the offer, the Keep dialog (where,
// the masked preview, Save), the "changed meanwhile" and "can't read"
// messages, and Not now. Backend calls are mocked with page.route(); nothing
// is written anywhere.

const SKIP_NETWORK_MONITORING = { annotation: [{ type: 'skipNetworkMonitoring' }] };
const SERVER = 'io.github.ptcg/pokemon-tcg-mcp';
const NAME = 'pokemon-tcg-mcp';
const NEED = { name: 'PTCG_API_KEY', description: 'API key from pokemontcg.io', kind: 'env', env_var: 'PTCG_API_KEY' };

function offer(more: Record<string, unknown> = {}) {
  return {
    server: SERVER,
    scope: 'run',
    config_name: NAME,
    agents: ['main'],
    state: 'offered',
    kept_place: null,
    message: `Keep ${NAME} in your Claude Code config`,
    needs: [{ ...NEED, held: true }],
    env_notes: [],
    ...more,
  };
}

const LOCAL_PREVIEW = {
  server: SERVER,
  scope: 'run',
  config_name: NAME,
  place: 'local',
  label: 'Just me (local)',
  note: 'Saved in ~/.claude.json for this project only.',
  file: '~/.claude.json',
  preview: JSON.stringify(
    { projects: { '/work/app': { mcpServers: { [NAME]: { type: 'stdio', command: 'npx', args: ['-y', 'pokemon-tcg-mcp@1.2.0'], env: { PTCG_API_KEY: '••••' } } } } } },
    null,
    2,
  ),
  settings_preview: null,
  needs_values: [],
  env_notes: [],
  method: 'cli',
  method_note: "Saved by Claude Code (claude mcp add-json), so an open Claude Code session won't undo it.",
  backup_note: '~/.claude.json is backed up to ~/.claude-wrapper/backups first (the last 5 are kept). Like the file itself, the backups hold every key in it.',
  warnings: [],
  hold_minutes: 30,
  expected_hash: 'hash-local',
};

const PROJECT_PREVIEW = {
  ...LOCAL_PREVIEW,
  place: 'project',
  label: 'This project, shared (.mcp.json)',
  note: 'Committed with the project; anyone who opens it can start this server.',
  file: '.mcp.json',
  preview: JSON.stringify({ mcpServers: { [NAME]: { type: 'stdio', command: 'npx', args: ['-y', 'pokemon-tcg-mcp@1.2.0'], env: { PTCG_API_KEY: '${PTCG_API_KEY}' } } } }, null, 2),
  settings_preview: JSON.stringify({ enabledMcpjsonServers: [NAME] }, null, 2),
  env_notes: ['Set PTCG_API_KEY in your environment before using it'],
  method: 'file',
  method_note: null,
  backup_note: null,
  expected_hash: 'hash-project',
};

// The places as the backend describes them (the dialog shows this text).
const PLACES = [
  { place: 'project', label: 'This project, shared (.mcp.json)', note: 'Committed with the project; anyone who opens it can start this server.' },
  { place: 'local', label: 'Just me (local)', note: 'Saved in ~/.claude.json for this project only.' },
];
const offersBody = (offers: unknown[]) => ({ offers, places: PLACES, hold_minutes: 30 });

// The agent's approved node for the found server: offers are asked for only
// when a run used one.
const FOUND_NODE = {
  node_id: 'cards',
  topic: 'Pokémon card prices',
  source: 'mcp',
  source_ref: SERVER,
  neighbors: [],
  required: true,
  mcp_server: { name: SERVER, scope: 'run', tools: [], uses_credentials: true, origin: 'registry' },
  status: null,
  telemetry: null,
  live_stream: null,
  checkpoint_ref: null,
};

// The offers the fake list returns. Like the real backend, it reflects a keep
// or a dismiss once one has succeeded (the page re-reads it afterwards).
let shown: unknown[] = [];

/** A fake keep reply that the fake list then also returns. */
function remember<T extends { server: string }>(updated: T): T {
  shown = shown.map((o) => ((o as { server: string }).server === updated.server ? updated : o));
  return updated;
}

async function finishedRun(page: Page, offers: unknown[]) {
  shown = [...offers];
  await page.route('**/api/runs/run-1/keep-offers', (route: Route) => route.fulfill(json(offersBody(shown))));
  const live = await startRun(page, view({ main: 'executing' }, 'executing'));
  await live.send(
    view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed', { main: { nodes: [FOUND_NODE] } }),
    { end: true },
  );
  return live;
}

const dialog = (page: Page) => page.getByRole('dialog', { name: `Keep ${NAME} in your Claude Code config` });
const runOffer = (page: Page) => page.getByTestId('keep-offer-run');

test.describe('Keep a found server', () => {
  test('[P0] the finished run offers it, and the local preview masks the key', async ({ page }) => {
    const kept: unknown[] = [];
    await page.route('**/api/runs/run-1/keep-offers/**/preview', (route: Route) =>
      route.fulfill(json(route.request().postDataJSON().place === 'local' ? LOCAL_PREVIEW : PROJECT_PREVIEW)),
    );
    await page.route('**/api/runs/run-1/keep-offers/**/keep', (route: Route) => {
      kept.push(route.request().postDataJSON());
      return route.fulfill(json(remember(offer({ state: 'kept', kept_place: 'local', message: `Kept ${NAME} in ~/.claude.json (just you)` }))));
    });
    await finishedRun(page, [offer()]);

    await expect(runOffer(page)).toContainText(`Keep ${NAME} in your Claude Code config`);
    await runOffer(page).getByRole('button', { name: `Keep ${NAME}` }).click();
    const keep = dialog(page);
    await expect(keep).toBeVisible();
    // Nothing is previewed (or written) until a place is chosen.
    await expect(keep.getByTestId('keep-preview')).toHaveCount(0);

    await keep.getByLabel('Just me (local)').check();
    await expect(keep.getByText('Saved in ~/.claude.json for this project only.')).toBeVisible();
    await expect(keep.getByTestId('keep-preview')).toContainText('"PTCG_API_KEY": "••••"');
    expect(kept).toEqual([]);

    await keep.getByRole('button', { name: 'Save' }).click();
    await expect(keep.getByTestId('keep-result')).toHaveText(`Kept ${NAME} in ~/.claude.json (just you)`);
    expect(kept).toEqual([{ place: 'local', scope: 'run', name: NAME, expected_hash: 'hash-local' }]);
    await keep.getByRole('button', { name: 'Close' }).first().click();
    await expect(runOffer(page)).toHaveText(`Kept ${NAME} in ~/.claude.json (just you)`);
  });

  test('[P0] the project preview shows references only, and what to set', async ({ page }) => {
    await page.route('**/api/runs/run-1/keep-offers/**/preview', (route: Route) => route.fulfill(json(PROJECT_PREVIEW)));
    await finishedRun(page, [offer()]);

    await runOffer(page).getByRole('button', { name: `Keep ${NAME}` }).click();
    await dialog(page).getByLabel('This project, shared (.mcp.json)').check();
    await expect(dialog(page).getByText('Committed with the project; anyone who opens it can start this server.')).toBeVisible();
    await expect(dialog(page).getByTestId('keep-preview')).toContainText('"PTCG_API_KEY": "${PTCG_API_KEY}"');
    await expect(dialog(page).getByTestId('keep-settings-preview')).toContainText(NAME);
    await expect(dialog(page).getByText('Set PTCG_API_KEY in your environment before using it')).toBeVisible();
  });

  test('[P0] an expired key is asked for in a password field', async ({ page }) => {
    const kept: unknown[] = [];
    await page.route('**/api/runs/run-1/keep-offers/**/preview', (route: Route) =>
      route.fulfill(json({ ...LOCAL_PREVIEW, needs_values: [{ ...NEED, held: false }] })),
    );
    await page.route('**/api/runs/run-1/keep-offers/**/keep', (route: Route) => {
      kept.push(route.request().postDataJSON());
      return route.fulfill(json(remember(offer({ state: 'kept', kept_place: 'local', message: `Kept ${NAME} in ~/.claude.json (just you)` }))));
    });
    await finishedRun(page, [offer({ needs: [{ ...NEED, held: false }] })]);

    await runOffer(page).getByRole('button', { name: `Keep ${NAME}` }).click();
    await dialog(page).getByLabel('Just me (local)').check();
    const field = dialog(page).getByLabel('PTCG_API_KEY');
    await expect(field).toHaveAttribute('type', 'password');
    await dialog(page).getByRole('button', { name: 'Save' }).click();
    await expect(dialog(page).getByTestId('keep-error')).toHaveText('Fill in every field.');
    expect(kept).toEqual([]);

    await field.fill('sk-typed');
    await dialog(page).getByRole('button', { name: 'Save' }).click();
    await expect.poll(() => kept).toEqual([
      { place: 'local', scope: 'run', name: NAME, expected_hash: 'hash-local', values: { PTCG_API_KEY: 'sk-typed' } },
    ]);
  });

  test('[P0] a config changed meanwhile is not written and can be reviewed again', SKIP_NETWORK_MONITORING, async ({ page }) => {
    let previews = 0;
    await page.route('**/api/runs/run-1/keep-offers/**/preview', (route: Route) => {
      previews += 1;
      return route.fulfill(json(LOCAL_PREVIEW));
    });
    await page.route('**/api/runs/run-1/keep-offers/**/keep', (route: Route) =>
      route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'keep.config_changed', message: 'Your config changed; review again', node_id: null }),
      }),
    );
    await finishedRun(page, [offer()]);

    await runOffer(page).getByRole('button', { name: `Keep ${NAME}` }).click();
    await dialog(page).getByLabel('Just me (local)').check();
    await dialog(page).getByRole('button', { name: 'Save' }).click();
    await expect(dialog(page).getByTestId('keep-error')).toHaveText('Your config changed; review again');
    await dialog(page).getByRole('button', { name: 'Review again' }).click();
    await expect.poll(() => previews).toBe(2);
    await expect(dialog(page).getByTestId('keep-preview')).toBeVisible();
  });

  test('[P0] a file that can\'t be read says so', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await page.route('**/api/runs/run-1/keep-offers/**/preview', (route: Route) =>
      route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({
          error_code: 'keep.unreadable',
          message: "Couldn't read ~/.claude.json; fix it or save to the other place",
          node_id: null,
        }),
      }),
    );
    await finishedRun(page, [offer()]);

    await runOffer(page).getByRole('button', { name: `Keep ${NAME}` }).click();
    await dialog(page).getByLabel('Just me (local)').check();
    await expect(dialog(page).getByTestId('keep-error')).toHaveText(
      "Couldn't read ~/.claude.json; fix it or save to the other place",
    );
    await expect(dialog(page).getByTestId('keep-preview')).toHaveCount(0);
  });

  test('[P0] Not now removes the offer for the run', async ({ page }) => {
    await page.route('**/api/runs/run-1/keep-offers/**/dismiss*', (route: Route) =>
      route.fulfill(json(offersBody((shown = [offer({ state: 'dismissed', message: 'Not kept' })])))),
    );
    await finishedRun(page, [offer()]);

    await runOffer(page).getByRole('button', { name: `Not now: ${NAME}` }).click();
    await expect(runOffer(page)).toHaveCount(0);
  });

  test('[P1] a server already in the config says so, with no Keep button', async ({ page }) => {
    await finishedRun(page, [offer({ state: 'exists', message: `${NAME} is already in your config` })]);
    await expect(runOffer(page)).toHaveText(`${NAME} is already in your config`);
    await expect(runOffer(page).getByRole('button')).toHaveCount(0);
  });

  test('[P1] the offer is shown once, at run level only', async ({ page }) => {
    await finishedRun(page, [offer()]);
    await expect(runOffer(page)).toHaveCount(1);
    await page.getByRole('button', { name: 'Show details of main' }).click();
    await expect(runOffer(page)).toHaveCount(1);
  });

  test('[P1] a failure to load the offers is shown', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await page.route('**/api/runs/run-1/keep-offers', (route: Route) =>
      route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'runs.store_unavailable', message: 'Run storage (Redis) is not reachable.', node_id: null }),
      }),
    );
    const live = await startRun(page, view({ main: 'executing' }, 'executing'));
    await live.send(
      view({ main: 'completed', 'api-worker': 'completed', 'docs-worker': 'completed' }, 'completed', { main: { nodes: [FOUND_NODE] } }),
      { end: true },
    );
    await expect(page.getByTestId('keep-offers-error')).toHaveText(
      "Couldn't check which servers you can keep: Run storage (Redis) is not reachable.",
    );
  });

  test('[P0] a key that ran out while saving brings up its field', SKIP_NETWORK_MONITORING, async ({ page }) => {
    let previews = 0;
    await page.route('**/api/runs/run-1/keep-offers/**/preview', (route: Route) => {
      previews += 1;
      return route.fulfill(json(previews === 1 ? LOCAL_PREVIEW : { ...LOCAL_PREVIEW, needs_values: [{ ...NEED, held: false }] }));
    });
    await page.route('**/api/runs/run-1/keep-offers/**/keep', (route: Route) =>
      route.fulfill({
        status: 422,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'keep.invalid_values', message: 'Fill in every field.', node_id: null }),
      }),
    );
    await finishedRun(page, [offer()]);

    await runOffer(page).getByRole('button', { name: `Keep ${NAME}` }).click();
    await dialog(page).getByLabel('Just me (local)').check();
    await dialog(page).getByRole('button', { name: 'Save' }).click();
    await expect(dialog(page).getByLabel('PTCG_API_KEY')).toHaveAttribute('type', 'password');
    await expect(dialog(page).getByTestId('keep-error')).toHaveText('Fill in every field.');
    expect(previews).toBe(2);
  });

  test('[P1] Review again appears for the config-changed code, not for other text', SKIP_NETWORK_MONITORING, async ({ page }) => {
    await page.route('**/api/runs/run-1/keep-offers/**/preview', (route: Route) => route.fulfill(json(LOCAL_PREVIEW)));
    await page.route('**/api/runs/run-1/keep-offers/**/keep', (route: Route) =>
      route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ error_code: 'keep.write_failed', message: 'Your config changed; review again', node_id: null }),
      }),
    );
    await finishedRun(page, [offer()]);

    await runOffer(page).getByRole('button', { name: `Keep ${NAME}` }).click();
    await dialog(page).getByLabel('Just me (local)').check();
    await dialog(page).getByRole('button', { name: 'Save' }).click();
    await expect(dialog(page).getByTestId('keep-error')).toBeVisible();
    await expect(dialog(page).getByRole('button', { name: 'Review again' })).toHaveCount(0);
  });
});
